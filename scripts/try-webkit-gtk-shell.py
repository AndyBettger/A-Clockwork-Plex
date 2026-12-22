#!/usr/bin/env python3
"""Developer-only GTK3/WebKitGTK ACP rendering probe (issue #94).

This is NOT the production shell or a replacement for Chromium. It uses a
loopback-only GET/HEAD proxy to reject requests that would change the running
ACP backend. Pages can be inspected using F1-F5, with same-document routing
available through an explicit trial. Controller POSTs and Settings saves are
intentionally not tested here.

No app services, Flatpak, CamillaDSP/ALSA, Squeekboard or autostart touched.
"""
from __future__ import annotations

import argparse
import http.client
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
import signal
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
from urllib.parse import urlsplit

ACP_HOST = "127.0.0.1"
ACP_PORT = 8088
PAGES = ("clock", "weather", "news", "airplay", "settings")
MAX_SECONDS = 300
FORWARD_HEADERS = ("Accept", "Accept-Language", "Cookie", "If-Modified-Since",
                   "If-None-Match", "Range", "User-Agent")
RESPONSE_HEADERS = ("Content-Type", "Content-Length", "Content-Encoding",
                    "Cache-Control", "ETag", "Last-Modified", "Set-Cookie",
                    "Location", "Vary", "Content-Range", "Accept-Ranges")

# EXPERIMENT ONLY. Force each Weather rain panel to include every contained
# gauge in its intrinsic size, while preserving the existing horizontal rail.
# Injected only into this ephemeral WebKit view when --rain-width-trial is set;
# never change accepted production Chromium styles.
RAIN_WIDTH_TRIAL_CSS = """
body.mode-weather .rain-overview-scroll > .rain-subpanel {
  flex: 0 0 auto !important;
  inline-size: max-content !important;
  min-inline-size: max-content !important;
  max-inline-size: none !important;
}
body.mode-weather .rain-overview-scroll > .rain-subpanel > .rain-gauge-row {
  display: grid !important;
  grid-auto-flow: column !important;
  grid-auto-columns: clamp(150px, 21vw, 190px) !important;
  grid-template-columns: none !important;
  /* Retain the intrinsic width fix, but fill the stretched subpanel height.
     Otherwise Today cards are short when History has a taller content row. */
  flex: 1 1 auto !important;
  inline-size: max-content !important;
  min-inline-size: max-content !important;
  align-items: stretch !important;
}
body.mode-weather .rain-overview-scroll .rain-gauge-card {
  flex-shrink: 0 !important;
}
"""

# EXPERIMENT ONLY. The original proximity scroll-snap snaps short touch
# drags back to the first subpanel when the first snap point is still closest.
# Keep horizontal touch panning but remove snap only in this WebKit view.
RAIN_TOUCH_TRIAL_CSS = """
body.mode-weather .rain-overview-scroll {
  scroll-snap-type: none !important;
  touch-action: pan-x !important;
  overscroll-behavior-inline: contain !important;
}
body.mode-weather .rain-overview-scroll > .rain-subpanel {
  scroll-snap-align: none !important;
}
"""


# EXPERIMENT ONLY. Horizontal flicks sometimes return to the previous native
# scroll position on WebKitGTK while gentle dragging works. For one bounded
# trial, let the browser keep vertical panning and manage only horizontal touch
# displacement for Rain and the two forecast strips. No kinetic momentum yet;
# release must retain the exact position reached by the gesture.
WEATHER_FLICK_TRIAL_CSS = """
body.mode-weather :is(.rain-overview-scroll, .weather-forecast-strip) {
  scroll-snap-type: none !important;
  scroll-behavior: auto !important;
  touch-action: pan-y !important;
  overscroll-behavior-inline: contain !important;
}
body.mode-weather :is(.rain-subpanel, .weather-forecast-card) {
  scroll-snap-align: none !important;
}
"""

WEATHER_FLICK_TRIAL_SCRIPT = r"""
(() => {
  if (window.__acpWebkitFlickTrialLoaded) return;
  window.__acpWebkitFlickTrialLoaded = true;
  const selector = '.rain-overview-scroll, .weather-forecast-strip';
  const status = {starts: 0, moves: 0, finishes: 0, cancels: 0,
                  last: null};
  window.__acpWebkitFlickMetrics = status;
  let gesture = null;
  function touchById(event, id) {
    return [...event.changedTouches].find(touch => touch.identifier === id)
      || [...event.touches].find(touch => touch.identifier === id);
  }
  document.addEventListener('touchstart', event => {
    if (event.touches.length !== 1 || !(event.target instanceof Element)) {
      gesture = null;
      return;
    }
    const strip = event.target.closest(selector);
    if (!strip || strip.scrollWidth <= strip.clientWidth + 1) return;
    const touch = event.touches[0];
    gesture = {strip, id: touch.identifier,
               x: touch.clientX, y: touch.clientY,
               startScroll: strip.scrollLeft, axis: null};
    status.starts += 1;
  }, {passive: true, capture: true});
  document.addEventListener('touchmove', event => {
    if (!gesture) return;
    const touch = touchById(event, gesture.id);
    if (!touch) return;
    const dx = touch.clientX - gesture.x;
    const dy = touch.clientY - gesture.y;
    if (!gesture.axis) {
      if (Math.max(Math.abs(dx), Math.abs(dy)) < 8) return;
      gesture.axis = Math.abs(dx) >= Math.abs(dy) * 1.2
        ? 'horizontal' : 'vertical';
    }
    if (gesture.axis !== 'horizontal') return; // preserve native vertical scroll
    if (event.cancelable) event.preventDefault();
    const maxScroll = Math.max(0,
      gesture.strip.scrollWidth - gesture.strip.clientWidth);
    gesture.strip.scrollLeft = Math.min(maxScroll,
      Math.max(0, gesture.startScroll - dx));
    status.moves += 1;
    status.last = {
      row: gesture.strip.classList.contains('rain-overview-scroll')
        ? 'rain' : gesture.strip.classList.contains('is-daily')
          ? 'daily' : 'hourly',
      axis: 'horizontal', dx: Math.round(dx),
      scrollLeft: Math.round(gesture.strip.scrollLeft)
    };
  }, {passive: false, capture: true});
  const finish = (event, cancelled) => {
    if (!gesture) return;
    const touch = [...event.changedTouches].find(t => t.identifier === gesture.id);
    if (!touch) return;
    if (cancelled) status.cancels += 1;
    else status.finishes += 1;
    if (gesture.axis === 'horizontal') {
      status.last = {...status.last, finished: !cancelled,
                     scrollLeft: Math.round(gesture.strip.scrollLeft)};
    }
    gesture = null;
  };
  document.addEventListener('touchend', event => finish(event, false),
                            {passive: true, capture: true});
  document.addEventListener('touchcancel', event => finish(event, true),
                            {passive: true, capture: true});
})()
"""

# Read-only DOM geometry; reports CSS pixel positions, not VNC-scaled pixels.
# Positive overflow means a gauge extends beyond its owning subpanel.
RAIN_LAYOUT_METRICS_SCRIPT = r"""
(() => {
 const root = document.querySelector('.rain-overview-scroll');
 if (!root) return JSON.stringify({status: 'no-rain-layout'});
 const sections = [...root.querySelectorAll('.rain-subpanel')].map(panel => {
   const r = panel.getBoundingClientRect();
   const gauges = [...panel.querySelectorAll('.rain-gauge-card')];
   const last = gauges[gauges.length - 1]?.getBoundingClientRect();
   const row = panel.querySelector('.rain-gauge-row');
   const rowBox = row?.getBoundingClientRect();
   const cardHeights = gauges.map(gauge => Math.round(gauge.getBoundingClientRect().height));
   const fillHeights = gauges.map(gauge =>
     Math.round(gauge.querySelector('.rain-gauge')?.getBoundingClientRect().height || 0));
   return {
     name: panel.classList.contains('rain-current-subpanel') ? 'today' : 'history',
     panelWidth: Math.round(r.width), panelHeight: Math.round(r.height),
     rowHeight: rowBox ? Math.round(rowBox.height) : 0,
     minCardHeight: Math.min(...cardHeights), maxCardHeight: Math.max(...cardHeights),
     minGaugeHeight: Math.min(...fillHeights), maxGaugeHeight: Math.max(...fillHeights),
     gaugeCount: gauges.length,
     lastGaugeRight: last ? Math.round(last.right) : null,
     panelRight: Math.round(r.right),
     overflow: last ? Math.round(Math.max(0, last.right - r.right)) : 0
   };
 });
 return JSON.stringify({
   status: 'ok', viewport: window.innerWidth,
   railWidth: Math.round(root.getBoundingClientRect().width),
   railScrollWidth: root.scrollWidth,
   railScrollLeft: Math.round(root.scrollLeft),
   snapType: getComputedStyle(root).scrollSnapType,
   touchAction: getComputedStyle(root).touchAction,
   forecast: [...document.querySelectorAll('.weather-forecast-strip')]
     .map(strip => ({
       type: strip.classList.contains('is-daily') ? 'daily' : 'hourly',
       scrollLeft: Math.round(strip.scrollLeft),
       snapType: getComputedStyle(strip).scrollSnapType,
       touchAction: getComputedStyle(strip).touchAction
     })),
   flick: window.__acpWebkitFlickMetrics || null,
   sections
 });
})()
"""


# ONE-DOCUMENT FEASIBILITY TRIAL. Existing ACP ACPSurfaceHost registration,
# mounted HTML and spatial commits remain the implementation authority.
# The injected JS is a probe-only keyboard bridge and diagnostics, not a
# replacement router. It uses only GET /api/surfaces/* through the proxy;
# POST mode sync is still denied by the existing fail-closed proxy.
# Deliberately destructive VISUAL ISOLATION trials, scoped to the ephemeral
# WebKit instance. F6 hides outgoing/intermediate clones so the live incoming
# page remains the only renderer of page content; this leaves an expected
# dark gap during slides and is NOT a candidate animation design. F7 removes
# blurred navigation backdrops while preserving navigation and click targets.
# F11 compares layout-positioned drawer/handle movement instead of animated
# translate/opacity. All begin OFF in this WebView only.
SURFACE_COMPOSITOR_ISOLATION_CSS = """
html.acp-webkit-hide-outgoing-trial .acp-spatial-outgoing-live-clone {
  visibility: hidden !important;
}
html.acp-webkit-flat-nav-trial .nav-drawer,
html.acp-webkit-flat-nav-trial .nav-backdrop {
  -webkit-backdrop-filter: none !important;
  backdrop-filter: none !important;
}
/* Keep bottom unchanged: nav-drawer.js reads its computed value when measuring
   reveal height. Animating bottom itself would feed that measurement back into
   the moving geometry. Margins move fixed boxes without changing that input. */
html.acp-webkit-layout-nav-trial .nav-drawer {
  translate: -50% 0 !important;
  margin-bottom: calc(0px - var(--acp-navigation-reveal-height, 74px)) !important;
  transition:
    margin-bottom var(--acp-navigation-transition-duration) cubic-bezier(.16, .84, .24, 1),
    visibility 0s linear var(--acp-navigation-transition-duration) !important;
}
html.acp-webkit-layout-nav-trial body.nav-open .nav-drawer {
  margin-bottom: 0px !important;
  transition-delay: 0s !important;
}
html.acp-webkit-layout-nav-trial .nav-handle {
  translate: -50% 0 !important;
  margin-bottom: 0px !important;
  opacity: 1 !important;
  transition: margin-bottom var(--acp-navigation-transition-duration)
    cubic-bezier(.16, .84, .24, 1) !important;
}
html.acp-webkit-layout-nav-trial body.nav-open .nav-handle {
  margin-bottom: var(--acp-navigation-reveal-height, 74px) !important;
}
@media (prefers-reduced-motion: reduce) {
  html.acp-webkit-layout-nav-trial .nav-drawer,
  html.acp-webkit-layout-nav-trial .nav-handle {
    transition-duration: 1ms !important;
    transition-delay: 0s !important;
  }
}
"""

# EXPERIMENT ONLY. An identity 3D transform creates a News stacking context
# and lets WebKit choose a separate compositing layer. Keep its actual layout,
# scrollbars, ticker, shadows and colors; do not transform the source guard or
# shell chrome. This is a renderer comparison, not a claim about GPU allocation.
NEWS_LAYER_TRIAL_CSS = """
html.acp-webkit-news-layer-trial body.mode-news
> main.screen:not(.acp-spatial-outgoing-live-clone) .news-page {
  transform: translateZ(0) !important;
}
"""


SURFACE_TRANSITION_TRIAL_SCRIPT = r"""
(() => {
  if (window.__acpWebkitSurfaceTrial) return;
  const allow = ['clock', 'weather', 'news', 'airplay', 'settings'];
  const state = {
    requests: 0, changed: 0, settled: 0, failures: 0,
    last: null, lastObserved: null, recentRoutes: [],
    navChanges: 0, recentNavigation: [],
  };
  // No animation-frame polling: record logical chrome changes independently
  // of routing. The old log signature omitted even nav-only open/close events.
  let previousNavigation = null;
  const observeNavigation = () => {
    const classes = document.body.classList;
    const snapshot = {
      open: classes.contains('nav-open'), mode: classes.contains('nav-mode'),
      audio: classes.contains('nav-audio-open'), gtkOwned: classes.contains('acp-b4-gtk-owned'),
    };
    const signature = JSON.stringify(snapshot);
    if (signature === previousNavigation) return;
    const initial = previousNavigation === null;
    previousNavigation = signature;
    if (!initial) state.navChanges += 1;
    state.recentNavigation.push({ atMs: Math.round(performance.now()), initial, ...snapshot });
    if (state.recentNavigation.length > 16) state.recentNavigation.shift();
  };
  observeNavigation();
  new MutationObserver(observeNavigation).observe(document.body, {
    attributes: true, attributeFilter: ['class'],
  });
  let busy = false;
  const started = new Map();
  document.addEventListener('acp:surface-changed', (event) => {
    state.changed += 1;
    const detail = event.detail || {};
    started.set(detail.surface, performance.now());
    state.lastObserved = {
      phase: 'changed', from: detail.from || null,
      target: detail.surface || null, source: detail.source || null,
    };
  });
  document.addEventListener('acp:surface-settled', (event) => {
    state.settled += 1;
    const detail = event.detail || {};
    const openedAt = started.get(detail.surface);
    started.delete(detail.surface);
    state.lastObserved = {
      phase: 'settled', from: detail.from || null,
      target: detail.surface || null, source: detail.source || null,
      elapsedMs: Number.isFinite(openedAt)
        ? Math.round(performance.now() - openedAt) : null,
    };
    state.recentRoutes.push(state.lastObserved);
    if (state.recentRoutes.length > 8) state.recentRoutes.shift();
  });
  window.__acpWebkitSurfaceTrial = {
    state,
    async navigate(target, kind) {
      if (!allow.includes(target) || !['spatial', 'configured', 'cover-reveal'].includes(kind)) {
        state.failures += 1;
        state.last = {reason: 'invalid-args', target, kind};
        return;
      }
      if (busy) return;
      const host = window.ACPSurfaceHost;
      if (!host?.canNavigate?.(target)) {
        state.failures += 1;
        state.last = {reason: 'surface-host-not-ready', target};
        return;
      }
      const from = host.activeSurface();
      const order = window.ACPWorkspaceTopology?.acpSurfaceOrder?.() || [];
      const a = order.indexOf(from);
      const b = order.indexOf(target);
      const direction = (a >= 0 && b >= 0 && a !== b)
        ? (b > a ? 'forward' : 'reverse') : '';
      const options = {
        history: false,
        source: 'webkit-read-only-surface-trial',
      };
      const configuredStyle = window.ACPDashboardPreferences?.read?.().transitionStyle
        || document.documentElement.dataset.transitionStyle;
      if (direction && (kind === 'spatial'
          || (kind === 'configured' && configuredStyle === 'spatial-row'))) {
        options.spatialCommitDirection = direction;
      }
      const navigationEntry = performance.getEntriesByType('navigation')[0];
      const documentStarted = navigationEntry?.startTime ?? 0;
      const href = location.href;
      const started = performance.now();
      state.requests += 1;
      busy = true;
      try {
        const result = await host.navigate(target, options);
        const accepted = result?.handled === true && result?.accepted === true;
        if (!accepted) state.failures += 1;
        state.last = {
          from, target, kind, direction: options.spatialCommitDirection || 'none',
          configuredStyle: window.ACPDashboardPreferences?.read?.().transitionStyle
            || document.documentElement.dataset.transitionStyle || 'unknown',
          viewTransitionsSupported: host.supportsViewTransitions?.() === true,
          accepted, reason: result?.reason || '',
          elapsedMs: Math.round(performance.now() - started),
          current: host.activeSurface(),
          sameDocument: location.href === href
            && (performance.getEntriesByType('navigation')[0]?.startTime ?? 0)
              === documentStarted
        };
      } catch (error) {
        state.failures += 1;
        state.last = {from, target, kind, accepted: false,
          reason: String(error?.message || error)};
      } finally {
        busy = false;
      }
    }
  };
})()
"""

CONFIGURED_TRANSITION_TRIAL_SCRIPT = r"""
// Never write a transition choice or duration. The fresh server document and
// ordinary preference bootstrap remain the Settings authority.
(() => {
  if (!window.__acpWebkitSurfaceTrial || window.__acpWebkitConfiguredTransitionTrial) return;
  window.__acpWebkitConfiguredTransitionTrial = true;
  window.__acpWebkitContentReadyTrial = true;
  window.__acpWebkitNewsLiveCoverTrial = true;
  window.__acpWebkitFrameStripTrial = true;
  window.__acpWebkitFadeCopyTrial = true;
})()
"""

COVER_REVEAL_TRIAL_SCRIPT = r"""
(() => {
  if (!window.__acpWebkitSurfaceTrial || window.__acpWebkitCoverRevealTrial) return;
  // Configured mode reuses navigation continuity and native observation only.
  // The historical Cover profile still forces its explicit local style.
  const root = document.documentElement;
  if (window.__acpWebkitConfiguredTransitionTrial !== true) {
    const keepPreviewStyle = () => {
      if (root.dataset.transitionStyle !== 'cover-reveal') root.dataset.transitionStyle = 'cover-reveal';
    };
    keepPreviewStyle();
    new MutationObserver(keepPreviewStyle).observe(root, {
      attributes: true, attributeFilter: ['data-transition-style'],
    });
  }
  root.classList.add('acp-webkit-layout-nav-trial');
  const state = {
    apiAvailable: typeof document.startViewTransition === 'function',
    started: 0, ready: 0, finished: 0, readyFailures: 0, finishFailures: 0,
    lastElapsedMs: null, lastError: null, lastPresentation: null,
  };
  window.__acpWebkitCoverRevealTrial = state;
  window.__acpWebkitNativeTransitions = state;
  if (!state.apiAvailable) return; // Observe the host's existing fallback.

  const original = document.startViewTransition;
  document.startViewTransition = function (...args) {
    const started = performance.now();
    const presentation = {
      style: window.ACPDashboardPreferences?.read?.().transitionStyle || root.dataset.transitionStyle,
      durationMs: Number(root.dataset.transitionDurationMs),
      cssDuration: window.getComputedStyle?.(root)?.getPropertyValue?.('--acp-transition-duration') || null,
      animationSample: null,
    };
    // Preserve native this/arguments, transition identity and promise results.
    // Observers do not replace ready/finished or consume callers' rejections.
    const transition = Reflect.apply(original, this, args);
    state.started += 1;
    state.lastPresentation = presentation;
    transition.ready.then(
      () => {
        state.ready += 1;
        // Passive, once per ready. Some builds do not expose snapshot effects.
        try {
          const effects = (document.getAnimations?.() || [])
            .filter(animation => /^acp-(in|out)-/.test(animation.animationName || ''))
            .map(animation => ({ name: animation.animationName,
              durationMs: animation.effect?.getComputedTiming?.().duration ?? null }));
          presentation.animationSample = { status: effects.length ? 'observed' : 'not-exposed', effects };
        } catch (_) {
          presentation.animationSample = { status: 'unavailable', effects: [] };
        }
      },
      (error) => {
        state.readyFailures += 1;
        state.lastError = String(error?.message || error);
      },
    );
    transition.finished.then(
      () => {
        state.finished += 1;
        state.lastElapsedMs = Math.round(performance.now() - started);
      },
      (error) => {
        state.finishFailures += 1;
        state.lastError = String(error?.message || error);
      },
    );
    return transition;
  };
})()
"""


def surface_transition_script(mode: str, content_ready: bool = False,
                              news_layer: bool = False, news_live_cover: bool = False) -> str:
    """Build only allowlisted, ephemeral document-end probe scripts."""
    if mode not in ("spatial", "configured", "cover-reveal"):
        raise ValueError("unsupported surface transition mode")
    if content_ready and mode != "cover-reveal":
        raise ValueError("content readiness trial requires cover-reveal mode")
    if news_layer and not content_ready:
        raise ValueError("News layer trial requires covered content preparation")
    if news_live_cover and not content_ready:
        raise ValueError("News live Cover trial requires covered content preparation")
    if news_layer and news_live_cover:
        raise ValueError("News layer and live Cover trials are mutually exclusive")
    if mode == "configured":
        return (SURFACE_TRANSITION_TRIAL_SCRIPT + ";\n" + CONFIGURED_TRANSITION_TRIAL_SCRIPT
                + ";\n" + COVER_REVEAL_TRIAL_SCRIPT)
    if mode == "cover-reveal":
        script = SURFACE_TRANSITION_TRIAL_SCRIPT + ";\n" + COVER_REVEAL_TRIAL_SCRIPT
        if content_ready:
            script += ";\nwindow.__acpWebkitContentReadyTrial = true;"
        if news_layer:
            script += ";\ndocument.documentElement.classList.add('acp-webkit-news-layer-trial');"
        if news_live_cover:
            script += ";\nwindow.__acpWebkitNewsLiveCoverTrial = true;"
        return script
    return SURFACE_TRANSITION_TRIAL_SCRIPT


SURFACE_TRANSITION_METRICS_SCRIPT = r"""
(() => {
 const trial = window.__acpWebkitSurfaceTrial;
 const host = window.ACPSurfaceHost;
 const root = document.documentElement;
 const news = document.querySelector('main.screen:not(.acp-spatial-outgoing-live-clone) '
   + '.acp-mounted-surface-news:not([hidden]) .news-page');
 const rect = (node) => {
   if (!node) return null;
   const box = node.getBoundingClientRect();
   return Object.fromEntries(['x', 'y', 'width', 'height'].map(key => [key, Math.round(box[key] * 10) / 10]));
 };
 return JSON.stringify({
   status: trial ? 'ready' : 'script-not-ready',
   availableSurfaces: window.ACPWorkspaceTopology?.acpSurfaceOrder?.() || [],
   active: host?.activeSurface?.() || null,
   mounted: window.ACPApplicationSurfaces?.surfaces?.() || [],
   transitionInFlight: host?.isTransitioning?.() || false,
   changed: trial?.state.changed || 0,
   settled: trial?.state.settled || 0,
   requests: trial?.state.requests || 0,
   failures: trial?.state.failures || 0,
   effectiveStyle: window.ACPDashboardPreferences?.read?.().transitionStyle
     || document.documentElement.dataset.transitionStyle || null,
   configuredDurationMs: window.ACPDashboardPreferences?.read?.().transitionDurationMs
     ?? Number(document.documentElement.dataset.transitionDurationMs || 300),
   prefersReducedMotion: window.matchMedia?.('(prefers-reduced-motion: reduce)')?.matches || false,
   coverReveal: window.__acpWebkitCoverRevealTrial || null,
   nativeTransitions: window.__acpWebkitNativeTransitions || null,
   configuredSettings: window.__acpWebkitConfiguredTransitionTrial === true ? (() => {
     const preferences = window.ACPDashboardPreferences;
     const current = preferences?.read?.() || {};
     const raw = {
       style: root.dataset.serverTransitionStyle,
       pageMs: Number(root.dataset.serverTransitionDurationMs),
       navMs: Number(root.dataset.serverNavigationTransitionDurationMs),
     };
     const saved = {
       style: preferences?.normaliseStyle?.(raw.style) || (raw.style === 'instant' ? 'none' : raw.style),
       pageMs: preferences?.normaliseDuration?.(raw.pageMs) ?? raw.pageMs,
       navMs: preferences?.normaliseNavigationDuration?.(raw.navMs) ?? raw.navMs,
     };
     const css = window.getComputedStyle?.(root);
     return { source: 'server-template', raw, saved,
       matches: current.transitionStyle === saved.style
         && current.transitionDurationMs === saved.pageMs
         && current.navigationTransitionDurationMs === saved.navMs,
       cssPageDuration: css?.getPropertyValue?.('--acp-transition-duration') || null,
       cssNavigationDuration: css?.getPropertyValue?.('--acp-navigation-transition-duration') || null,
     };
   })() : null,
   contentReadyTrial: window.__acpWebkitContentReadyTrial === true,
   contentReady: window.__acpWebkitContentReadyLast || null,
   coverStageApplied: window.__acpWebkitCoverStageApplied || 0,
   coverStage: window.__acpWebkitCoverStageLast || null,
   coverGuardCount: document.querySelectorAll('.acp-webkit-cover-staging-guard').length,
   newsLayerTrial: document.documentElement.classList.contains('acp-webkit-news-layer-trial'),
   newsLiveCoverTrial: window.__acpWebkitNewsLiveCoverTrial === true,
   newsLiveCoverApplied: window.__acpWebkitNewsLiveCoverApplied || 0,
   newsLiveCover: window.__acpWebkitNewsLiveCoverLast || null,
   newsCoverCount: document.querySelectorAll('.acp-webkit-news-cover-viewport').length,
   pageCopiesTrial: window.__acpWebkitFadeCopyTrial === true,
   pageCopiesApplied: window.__acpWebkitPageCopiesApplied || 0,
   pageCopies: window.__acpWebkitPageCopiesLast || null,
   pageCopyCount: document.querySelectorAll('.acp-webkit-page-copy-viewport').length,
   newsLayout: news ? {
     page: rect(news), transform: getComputedStyle(news).transform,
     rail: rect(news.querySelector('.news-rail')),
     storyPort: rect(news.querySelector('.news-story-list')),
     cards: [...news.querySelectorAll('.news-story-card')].slice(0, 3).map(card => ({
       box: rect(card), heading: rect(card.querySelector('h2')), summary: rect(card.querySelector('p')),
     })),
   } : null,
   astronomyNightActive: document.documentElement.classList.contains('acp-night-document-active')
     && document.documentElement.classList.contains('acp-night-style-astronomy'),
   last: trial?.state.last || null,
   lastObserved: trial?.state.lastObserved || null,
   recentRoutes: trial?.state.recentRoutes || [],
   navOpen: document.body.classList.contains('nav-open'),
   navMode: document.body.classList.contains('nav-mode'),
   navPointerFeedback: window.ACPNavPointerFeedback?.status?.() || null,
   navChanges: trial?.state.navChanges || 0,
   recentNavigation: trial?.state.recentNavigation || [],
   navigationPresentation: document.documentElement.dataset.navigationPresentation || 'overlay',
   navLayoutTrial: document.documentElement.classList.contains('acp-webkit-layout-nav-trial'),
   navChrome: (() => {
     const snapshot = (id) => {
       const node = document.getElementById(id);
       if (!node) return null;
       const style = getComputedStyle(node);
       return { top: Math.round(node.getBoundingClientRect().top),
         translate: style.translate, marginBottom: style.marginBottom,
         transitionDuration: style.transitionDuration,
         opacity: style.opacity, visibility: style.visibility };
     };
     return { drawer: snapshot('nav-drawer'), handle: snapshot('nav-handle') };
   })(),
   clonePaintSuppressed: document.documentElement.classList.contains('acp-webkit-hide-outgoing-trial'),
   navBlurDisabled: document.documentElement.classList.contains('acp-webkit-flat-nav-trial'),
   frameStripTrial: window.__acpWebkitFrameStripTrial === true,
   frameStripApplied: window.__acpWebkitFrameStripApplied || 0,
   frameStripCount: document.querySelectorAll('.acp-webkit-frame-strip-viewport').length,
   frameStripLast: window.__acpWebkitFrameStripLast || null,
   navDrawerFilter: (() => {
     const drawer = document.querySelector('.nav-drawer');
     if (!drawer) return null;
     const computed = getComputedStyle(drawer);
     return computed.backdropFilter || computed.webkitBackdropFilter || 'none';
   })(),
   outgoingCloneCount: document.querySelectorAll('.acp-spatial-outgoing-live-clone').length,
   screenTransform: document.querySelector('main.screen')?.style.transform || '',
   bodyTransitionClass: document.body.classList.contains('acp-spatial-live-commit')
 });
})()
"""


def valid_proxy_path(raw: str) -> bool:
    """Accept relative origin paths only, never absolute or network URLs."""
    if not raw.startswith("/") or raw.startswith("//") or "\\" in raw:
        return False
    if any(ch in raw for ch in ("\r", "\n", "\x00")):
        return False
    parsed = urlsplit(raw)
    return parsed.scheme == "" and parsed.netloc == ""


def make_proxy_handler(upstream_port: int = ACP_PORT):
    blocked_once: set[tuple[str, str]] = set()
    blocked_lock = threading.Lock()

    class ReadOnlyACPProxy(BaseHTTPRequestHandler):
        server_version = "ACP-WebKit-ReadOnly/0.1"

        def log_message(self, fmt, *args):
            # send_error() also calls log_message(); never print a write twice.
            return

        def do_GET(self):
            self._relay()

        def do_HEAD(self):
            self._relay()

        def do_POST(self):
            self._reject_write()

        def do_PUT(self):
            self._reject_write()

        def do_PATCH(self):
            self._reject_write()

        def do_DELETE(self):
            self._reject_write()

        def _reject_write(self):
            route = self.path.split("?", 1)[0]
            key = (self.command, route)
            with blocked_lock:
                first = key not in blocked_once
                if first:
                    blocked_once.add(key)
            if first:
                print(f"ACP WebKit probe: blocked {self.command} {route} "
                      "(further repeats suppressed)", flush=True)
            self.send_error(405, "Read-only WebKit preview: writes disabled")

        def _relay(self):
            if not valid_proxy_path(self.path):
                self.send_error(400, "Only local paths are permitted")
                return
            headers = {key: value for key in FORWARD_HEADERS
                       if (value := self.headers.get(key)) is not None}
            # Keep Flask URL generation on the preview's temporary origin.
            headers["Host"] = self.headers.get("Host", ACP_HOST)
            connection = http.client.HTTPConnection(ACP_HOST, upstream_port, timeout=5)
            try:
                connection.request(self.command, self.path, headers=headers)
                response = connection.getresponse()
                payload = response.read() if self.command == "GET" else b""
                self.send_response(response.status)
                for key in RESPONSE_HEADERS:
                    for value in response.headers.get_all(key, []):
                        self.send_header(key, value)
                self.end_headers()
                if self.command == "GET" and payload:
                    self.wfile.write(payload)
            except (BrokenPipeError, ConnectionResetError):
                # Browsers may abandon an in-flight GET when F1–F5 navigates.
                # This is an ordinary cancelled consumer, not a Flask failure.
                return
            except (OSError, http.client.HTTPException) as exc:
                try:
                    self.send_error(502, "ACP service unavailable")
                except OSError:
                    pass
                print(f"ACP WebKit probe: upstream error ({type(exc).__name__})",
                      flush=True)
            finally:
                connection.close()

    return ReadOnlyACPProxy


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true",
                      help="Check packages and ACP availability without opening a window.")
    mode.add_argument("--show", action="store_true",
                      help="Open the temporary GTK3/WebKit rendering probe.")
    parser.add_argument("--page", choices=PAGES, default="clock")
    parser.add_argument("--seconds", type=int, default=120)
    parser.add_argument("--width", type=int, default=853)
    parser.add_argument("--height", type=int, default=480)
    parser.add_argument("--fullscreen", action="store_true",
                        help="Opt in to fullscreen; windowed by default.")
    parser.add_argument("--rain-width-trial", action="store_true",
                        help="Apply experimental WebKit-only Rain panel sizing; "
                             "production CSS stays unchanged.")
    parser.add_argument("--rain-touch-trial", action="store_true",
                        help="Disable Rain scroll-snap and enable horizontal touch "
                             "panning in this temporary WebKit view only.")
    parser.add_argument("--weather-flick-trial", action="store_true",
                        help="Prototype controlled horizontal touch gestures for "
                             "Rain and hourly/daily forecast strips; no momentum.")
    parser.add_argument("--surface-transition-trial", action="store_true",
                        help="F1-F5 navigate existing ACP same-document mounted surfaces, "
                             "instead of reloading whole pages (read-only preview).")
    parser.add_argument("--surface-transition-mode",
                        choices=("spatial", "configured", "cover-reveal"), default="spatial",
                        help="Spatial Row, a Settings-driven profile with accepted WebKit fixes, "
                             "or an explicit Cover Reveal profile; "
                             "only with --surface-transition-trial.")
    parser.add_argument("--cover-content-ready-trial", action="store_true",
                        help="Prepare content behind the outgoing page before native snapshots; "
                             "only with the explicit Cover Reveal surface trial.")
    news_trials = parser.add_mutually_exclusive_group()
    news_trials.add_argument("--news-layer-trial", action="store_true",
                        help="Compare an independent News rendering layer; "
                             "requires --cover-content-ready-trial.")
    news_trials.add_argument("--news-live-cover-trial", action="store_true",
                        help="Reveal prepared News copies through width masks instead of native snapshots; "
                             "requires --cover-content-ready-trial.")
    args = parser.parse_args(argv)
    if args.surface_transition_mode != "spatial" and not args.surface_transition_trial:
        parser.error("--surface-transition-mode requires --surface-transition-trial")
    if args.cover_content_ready_trial and (
        not args.surface_transition_trial or args.surface_transition_mode != "cover-reveal"
    ):
        parser.error("--cover-content-ready-trial requires --surface-transition-trial "
                     "and --surface-transition-mode cover-reveal")
    if args.news_layer_trial and not args.cover_content_ready_trial:
        parser.error("--news-layer-trial requires --cover-content-ready-trial")
    if args.news_live_cover_trial and not args.cover_content_ready_trial:
        parser.error("--news-live-cover-trial requires --cover-content-ready-trial")
    if not 10 <= args.seconds <= MAX_SECONDS:
        parser.error("--seconds must be between 10 and 300")
    if not 480 <= args.width <= 3840 or not 320 <= args.height <= 2160:
        parser.error("window dimensions out of bounded probe range")
    return args


def probe_backend():
    connection = http.client.HTTPConnection(ACP_HOST, ACP_PORT, timeout=3)
    try:
        connection.request("HEAD", "/clock")
        response = connection.getresponse()
        response.read()
        print(f"ACP WebKit probe: local ACP HEAD /clock HTTP {response.status}",
              flush=True)
        return 200 <= response.status < 400
    except OSError as exc:
        print(f"ACP WebKit probe: backend unavailable ({exc})", flush=True)
        return False
    finally:
        connection.close()


def load_gtk_webkit():
    try:
        import gi
        gi.require_version("Gtk", "3.0")
        gi.require_version("WebKit2", "4.1")
        from gi.repository import Gtk, Gdk, GLib, WebKit2
        return Gtk, Gdk, GLib, WebKit2
    except (ImportError, ValueError) as exc:
        print(f"ACP WebKit probe: GTK/WebKit GI unavailable: {exc}", flush=True)
        print("Check: dpkg-query -W python3-gi gir1.2-gtk-3.0 "
              "gir1.2-webkit2-4.1 (do not install blindly).", flush=True)
        return None


def desktop_environment():
    if os.geteuid() == 0:
        print("ACP WebKit probe: run as your desktop user, not root.", flush=True)
        return False
    runtime = os.environ.setdefault("XDG_RUNTIME_DIR", f"/run/user/{os.getuid()}")
    candidates = []
    if os.environ.get("WAYLAND_DISPLAY"):
        candidates.append(os.environ["WAYLAND_DISPLAY"])
    candidates.append("wayland-0")
    try:
        candidates.extend(p.name for p in sorted(Path(runtime).glob("wayland-*")))
    except OSError:
        pass
    for name in dict.fromkeys(candidates):
        candidate = name if os.path.isabs(name) else str(Path(runtime) / name)
        if Path(candidate).exists():
            try:
                stat = Path(candidate).stat()
                if not socket_is_socket(stat.st_mode):
                    continue
            except OSError:
                continue
            os.environ["WAYLAND_DISPLAY"] = name
            os.environ.setdefault("GDK_BACKEND", "wayland")
            bus = Path(runtime) / "bus"
            if bus.exists():
                os.environ.setdefault("DBUS_SESSION_BUS_ADDRESS", "unix:path=" + str(bus))
            return True
    print(f"ACP WebKit probe: no usable Wayland socket under {runtime}", flush=True)
    return False


def socket_is_socket(mode: int):
    import stat
    return stat.S_ISSOCK(mode)


def renderer_diagnostic(environment=None):
    """Describe process-local WebKit rendering switches, without setting any."""
    values = os.environ if environment is None else environment
    if values.get("WEBKIT_DISABLE_DMABUF_RENDERER") == "1":
        return ("DMA-BUF renderer disabled (compatibility fallback; "
                "may reduce animation performance)")
    if values.get("WEBKIT_DMABUF_RENDERER_FORCE_SHM") == "1":
        return ("DMA-BUF renderer enabled, shared-memory buffer transport "
                "(experimental performance comparison)")
    return "default DMA-BUF buffer transport"


def start_proxy():
    server = ThreadingHTTPServer((ACP_HOST, 0), make_proxy_handler())
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever,
                              name="acp-webkit-probe-proxy", daemon=True)
    thread.start()
    return server, thread


def show_window(args, Gtk, Gdk, GLib, WebKit2):
    if not desktop_environment():
        return 2
    try:
        initialised = Gtk.init_check()
    except Exception as exc:
        print(f"ACP WebKit probe: GTK cannot connect to labwc ({exc})", flush=True)
        return 2
    if initialised is False or (isinstance(initialised, tuple) and not initialised[0]):
        print("ACP WebKit probe: GTK display initialization failed", flush=True)
        return 2

    server, worker = start_proxy()
    url_root = f"http://127.0.0.1:{server.server_port}"
    # Each WebKit top-level navigation has its own clock; the elapsed time
    # since window creation is NOT an individual page loading measurement.
    navigation = {"started": time.monotonic()}
    window = Gtk.Window(title="A Clockwork Plex — WebKitGTK dev probe")
    window.set_default_size(args.width, args.height)
    webview = WebKit2.WebView.new_with_context(WebKit2.WebContext.new_ephemeral())
    for active, css, label in (
        (args.rain_width_trial, RAIN_WIDTH_TRIAL_CSS, "Rain width"),
        (args.rain_touch_trial, RAIN_TOUCH_TRIAL_CSS, "Rain touch/no-snap"),
        (args.weather_flick_trial, WEATHER_FLICK_TRIAL_CSS,
         "Weather flick/forecast touch"),
        (args.surface_transition_trial, SURFACE_COMPOSITOR_ISOLATION_CSS,
         "Spatial/nav compositor isolation (both toggles OFF)"),
        (args.news_layer_trial, NEWS_LAYER_TRIAL_CSS, "News identity-transform layer"),
    ):
        if active:
            sheet = WebKit2.UserStyleSheet.new(
                css, WebKit2.UserContentInjectedFrames.TOP_FRAME,
                WebKit2.UserStyleLevel.USER, None, None)
            webview.get_user_content_manager().add_style_sheet(sheet)
            print(f"ACP WebKit probe: trial {label} stylesheet injected "
                  "(this WebView only; server CSS unchanged)", flush=True)
    if args.weather_flick_trial:
        # WebKit's document-end user script registers delegated listeners
        # before asynchronously generated forecast cards appear.
        injected = WebKit2.UserScript.new(
            WEATHER_FLICK_TRIAL_SCRIPT, WebKit2.UserContentInjectedFrames.TOP_FRAME,
            WebKit2.UserScriptInjectionTime.END, None, None)
        webview.get_user_content_manager().add_script(injected)
        print("ACP WebKit probe: touch-gesture JS enabled (prototype only, "
              "no momentum; native vertical panning retained)", flush=True)
    if args.surface_transition_trial:
        injected = WebKit2.UserScript.new(
            surface_transition_script(args.surface_transition_mode, args.cover_content_ready_trial,
                                      args.news_layer_trial, args.news_live_cover_trial),
            WebKit2.UserContentInjectedFrames.TOP_FRAME,
            WebKit2.UserScriptInjectionTime.END, None, None)
        webview.get_user_content_manager().add_script(injected)
        print("ACP WebKit probe: existing mounted-surface transition bridge "
              "enabled (single document; no backend writes)", flush=True)
    rgba = Gdk.RGBA()
    rgba.parse("#02040a")
    webview.set_background_color(rgba)
    window.add(webview)

    def quit_if_running():
        # GTK's SIGINT fallback may already have stopped the main loop.
        if Gtk.main_level() > 0:
            Gtk.main_quit()
        return False

    window.connect("destroy", lambda *_: quit_if_running())

    def report_rain_layout(view):
        # WebKitGTK >=2.40 supports this read-only evaluation API. The probe
        # runs against the same temporary origin and does not alter the DOM.
        def finished(result_view, result, _data):
            try:
                value = result_view.evaluate_javascript_finish(result)
                print("ACP WebKit probe: rain layout " + value.to_string(),
                      flush=True)
            except Exception as exc:
                print(f"ACP WebKit probe: rain layout measurement unavailable "
                      f"({type(exc).__name__}: {exc})", flush=True)
        try:
            view.evaluate_javascript(
                RAIN_LAYOUT_METRICS_SCRIPT, -1, None, None, None, finished, None)
        except Exception as exc:
            print(f"ACP WebKit probe: rain layout evaluation unavailable "
                  f"({type(exc).__name__}: {exc})", flush=True)
        return False

    last_reported_surface = {"signature": None}

    def report_surface_layout(view):
        # Read-only, sampled event diagnostics; captures page/menu transitions
        # even if F1-F5 were never pressed. Avoid a 120s flood of idle lines.
        def finished(result_view, result, _data):
            try:
                value = result_view.evaluate_javascript_finish(result)
                payload = value.to_string()
                state = json.loads(payload)
                signature = (
                    state.get("status"), state.get("active"),
                    state.get("requests"), state.get("changed"),
                    state.get("settled"), state.get("failures"),
                    state.get("transitionInFlight"),
                    state.get("navOpen"), state.get("navMode"), state.get("navChanges"),
                    json.dumps(state.get("navPointerFeedback"), sort_keys=True),
                    state.get("navLayoutTrial"),
                    state.get("effectiveStyle"),
                    json.dumps(state.get("coverReveal"), sort_keys=True),
                    json.dumps(state.get("configuredSettings"), sort_keys=True),
                    state.get("contentReadyTrial"),
                    json.dumps(state.get("contentReady"), sort_keys=True),
                    state.get("coverStageApplied"), state.get("coverGuardCount"),
                    json.dumps(state.get("coverStage"), sort_keys=True),
                    state.get("newsLayerTrial"),
                    state.get("newsLiveCoverTrial"), state.get("newsLiveCoverApplied"),
                    state.get("newsCoverCount"),
                    state.get("pageCopiesApplied"), state.get("pageCopyCount"),
                    json.dumps(state.get("pageCopies"), sort_keys=True),
                    json.dumps(state.get("newsLiveCover"), sort_keys=True),
                    json.dumps(state.get("newsLayout"), sort_keys=True),
                    state.get("outgoingCloneCount"),
                    state.get("clonePaintSuppressed"), state.get("navBlurDisabled"),
                    state.get("frameStripTrial"), state.get("frameStripApplied"),
                    state.get("frameStripCount"),
                )
                if signature != last_reported_surface["signature"]:
                    last_reported_surface["signature"] = signature
                    print("ACP WebKit probe: surface transition " + payload,
                          flush=True)
            except Exception as exc:
                print("ACP WebKit probe: surface transition metrics unavailable "
                      f"({type(exc).__name__}: {exc})", flush=True)
        try:
            view.evaluate_javascript(
                SURFACE_TRANSITION_METRICS_SCRIPT, -1, None, None, None,
                finished, None)
        except Exception as exc:
            print("ACP WebKit probe: surface transition status unavailable "
                  f"({type(exc).__name__}: {exc})", flush=True)
        return False

    def periodically_report_surface_layout(view):
        report_surface_layout(view)
        return True

    def on_load(view, event):
        if event == WebKit2.LoadEvent.STARTED:
            navigation["started"] = time.monotonic()
        elif event == WebKit2.LoadEvent.FINISHED:
            # FINISHED is the WebKit load event, not a first-paint/FPS metric.
            elapsed = time.monotonic() - navigation["started"]
            print(f"ACP WebKit probe: document load finished in {elapsed:.2f}s, "
                  f"title={view.get_title()!r}", flush=True)
            actual_window = window.get_size()
            actual_view = (view.get_allocated_width(), view.get_allocated_height())
            print(f"ACP WebKit probe: GTK window {actual_window[0]}x{actual_window[1]}, "
                  f"WebView {actual_view[0]}x{actual_view[1]} "
                  f"(requested {args.width}x{args.height})", flush=True)
            if actual_view[1] < args.height - 2 or actual_view[0] < args.width - 2:
                print("ACP WebKit probe: content viewport is smaller than requested "
                      "(window decorations or compositor size); use --fullscreen "
                      "to compare at the actual panel resolution.", flush=True)
            if args.surface_transition_trial:
                last_reported_surface["signature"] = None
                GLib.timeout_add(700, report_surface_layout, view)
            if view.get_uri() and urlsplit(view.get_uri()).path == "/weather":
                GLib.timeout_add(700, report_rain_layout, view)
                # Record the scroll position once more after the operator has
                # had time to drag; read-only and never forces scrollLeft.
                GLib.timeout_add_seconds(12, report_rain_layout, view)

    def on_failure(_view, _event, uri, error):
        print(f"ACP WebKit probe: LOAD FAILED {uri}: {error}", flush=True)
        return False

    def on_navigation(_view, decision, decision_type):
        if decision_type != WebKit2.PolicyDecisionType.NAVIGATION_ACTION:
            return False
        uri = decision.get_request().get_uri()
        if uri.startswith(url_root + "/"):
            return False
        print(f"ACP WebKit probe: external navigation blocked: {uri}",
              flush=True)
        decision.ignore()
        return True

    def on_key(_widget, event):
        key = Gdk.keyval_name(event.keyval)
        if key in ("Escape", "q", "Q") and (key == "Escape" or
                                            event.state & Gdk.ModifierType.CONTROL_MASK):
            quit_if_running()
            return True
        if key == "F8" and args.surface_transition_trial and args.surface_transition_mode == "configured":
            print("ACP WebKit probe: F8 reloading Clock to read saved Settings "
                  "(intentional document load; session deadline unchanged)", flush=True)
            webview.load_uri(url_root + f"/clock?acp-probe-settings={time.monotonic_ns()}")
            return True
        if key == "F10" and args.surface_transition_trial:
            # Retired F9 still flashed. F10 instead drives one joined row's
            # layout position on animation frames, with no Web Animations.
            # Avoid changing while a route is in flight; default OFF.
            javascript = (
                "(() => {"
                "if (!window.__acpWebkitSurfaceTrial) return 'not-ready';"
                "if (window.ACPSurfaceHost?.isTransitioning?.()) return 'busy';"
                "window.__acpWebkitFrameStripTrial = "
                "window.__acpWebkitFrameStripTrial !== true;"
                "return window.__acpWebkitFrameStripTrial ? 'on' : 'off';"
                "})()"
            )
            def after_strip_toggle(result_view, result, _data):
                try:
                    state = result_view.evaluate_javascript_finish(result).to_string()
                    print("ACP WebKit probe: F10 frame-driven spatial strip "
                          + state, flush=True)
                    report_surface_layout(result_view)
                except Exception as exc:
                    print("ACP WebKit probe: F10 toggle failed "
                          f"({type(exc).__name__}: {exc})", flush=True)
            try:
                webview.evaluate_javascript(
                    javascript, -1, None, None, None, after_strip_toggle, None)
            except Exception as exc:
                print(f"ACP WebKit probe: F10 invocation failed: {exc}",
                      flush=True)
            return True
        if key in ("F6", "F7", "F11") and args.surface_transition_trial:
            # No JS/DOM teardown: activate only pre-injected WebView-local CSS.
            # Ignore toggles mid-animation to keep each comparison bounded.
            css_class, purpose = {
                "F6": ("acp-webkit-hide-outgoing-trial", "outgoing-clone paint"),
                "F7": ("acp-webkit-flat-nav-trial", "navigation backdrop blur"),
                "F11": ("acp-webkit-layout-nav-trial", "layout-positioned navigation"),
            }[key]
            active_result, inactive_result = ("on", "off") if key == "F11" else ("off", "on")
            javascript = (
                "(() => {"
                "if (!window.__acpWebkitSurfaceTrial) return 'not-ready';"
                "if (window.ACPSurfaceHost?.isTransitioning?.()) return 'busy';"
                "const root = document.documentElement;"
                "const cls = " + json.dumps(css_class) + ";"
                "if (cls === 'acp-webkit-layout-nav-trial' && "
                "document.body.classList.contains('nav-open')) return 'close-nav-first';"
                "if (cls === 'acp-webkit-layout-nav-trial' && "
                "['nav-drawer','nav-handle'].some(id => "
                "(document.getElementById(id)?.getAnimations?.() || [])"
                ".some(animation => animation.playState === 'running'))) return 'nav-busy';"
                "root.classList.toggle(cls);"
                "return root.classList.contains(cls) ? " + json.dumps(active_result)
                + " : " + json.dumps(inactive_result) + ";"
                "})()"
            )
            def after_toggle(result_view, result, _data):
                try:
                    outcome = result_view.evaluate_javascript_finish(result).to_string()
                    print("ACP WebKit probe: " + key + " " + purpose +
                          " " + outcome, flush=True)
                    report_surface_layout(result_view)
                except Exception as exc:
                    print("ACP WebKit probe: visual isolation toggle failed "
                          f"({type(exc).__name__}: {exc})", flush=True)
            try:
                webview.evaluate_javascript(
                    javascript, -1, None, None, None, after_toggle, None)
            except Exception as exc:
                print(f"ACP WebKit probe: {key} invocation failed: {exc}",
                      flush=True)
            return True
        pages = {f"F{i+1}": page for i, page in enumerate(PAGES)}
        if key in pages:
            page = pages[key]
            if args.surface_transition_trial:
                print("ACP WebKit probe: F-key same-document request " +
                      page + " (" + args.surface_transition_mode + ")", flush=True)
                javascript = (
                    "window.__acpWebkitSurfaceTrial?.navigate("
                    + json.dumps(page) + ", "
                    + json.dumps(args.surface_transition_mode) + ");"
                )
                try:
                    # Safe: page is an allowlisted constant, both JS strings
                    # JSON escaped, and the backend proxy denies POSTs.
                    webview.evaluate_javascript(
                        javascript, -1, None, None, None, None, None)
                    GLib.timeout_add_seconds(3, report_surface_layout, webview)
                except Exception as exc:
                    print(f"ACP WebKit probe: transition invocation failed: {exc}",
                          flush=True)
            else:
                # Default remains the accepted independent GET rendering test.
                print(f"ACP WebKit probe: displaying /{page} (GET only)", flush=True)
                webview.load_uri(url_root + "/" + page)
            return True
        return False

    webview.connect("load-changed", on_load)
    webview.connect("load-failed", on_failure)
    webview.connect("decide-policy", on_navigation)
    window.connect("key-press-event", on_key)
    window.show_all()
    if args.fullscreen:
        window.fullscreen()
    print("ACP WebKit probe: temporary, ephemeral WebKit window; "
          "GET/HEAD-only localhost proxy, backend writes refused.", flush=True)
    print("ACP WebKit probe: F1 Clock | F2 Weather | F3 News | "
          "F4 AirPlay | F5 Settings | Esc exit", flush=True)
    if args.surface_transition_trial:
        print("ACP WebKit probe: F1-F5 use the existing ACP mounted-surface "
              "router, NOT a document reload; mode=" + args.surface_transition_mode,
              flush=True)
        print("ACP WebKit probe: F6 hides outgoing clone paint (dark gap); "
              "F7 removes nav blur; F10 moves one frame-driven spatial strip "
              "without Web Animations; F11 uses layout-positioned drawer/pill "
              "motion. Configured mode enables F10/F11; Cover enables F11. "
              "F9 retired.",
              flush=True)
        if args.surface_transition_mode == "configured":
            print("ACP WebKit probe: Settings-driven profile: saved style/page/nav durations; "
                  "no forced style. Content staging, News copies for Cover, "
                  "Grow/fade, Horizontal slide and Vertical lift frame-transform, Crossfade frame-opacity, "
                  "F10 spatial row and F11 navigation enabled. F8 reloads saved Settings "
                  "on Clock; session deadline unchanged. Save changes in the normal ACP "
                  "window; this proxy still refuses writes. Check configuredSettings, "
                  "nativeTransitions and renderer duration metrics.", flush=True)
        if args.surface_transition_mode == "cover-reveal":
            print("ACP WebKit probe: Cover Reveal profile: preview-only style, "
                  "existing configured duration, F11 navigation ON. F1-F5 and "
                  "the drawer use the ordinary ACP renderer; no spatial "
                  "intermediates. coverReveal counters observe native View "
                  "Transitions when the host selects that path.", flush=True)
            print("ACP WebKit probe: Cover content readiness trial "
                  + ("ON: source guard covers content preparation BEFORE native "
                     "snapshots; native callback only removes guard. Content wait "
                     "limited to 1800ms after script load. contentReady reports "
                     "settled/failed/timed-out; coverStage reports preparation/"
                     "handoff. Neither proves visual acceptance."
                     if args.cover_content_ready_trial else "OFF (baseline)."),
                  flush=True)
            print("ACP WebKit probe: News layer trial "
                  + ("ON (News identity 3D transform; check newsLayout geometry/transform)"
                     if args.news_layer_trial else "OFF (baseline)"), flush=True)
            print("ACP WebKit probe: News live Cover trial "
                  + ("ON (prepared page copies, width masks, no native News snapshot; "
                     "check newsLiveCover/newsCoverCount)"
                     if args.news_live_cover_trial else "OFF (baseline)"), flush=True)
    print(f"ACP WebKit probe: windowed={not args.fullscreen}, "
          f"limit={args.seconds}s; existing Chromium/Flatpak untouched.",
          flush=True)
    print("ACP WebKit probe: renderer " + renderer_diagnostic(), flush=True)
    try:
        engine_version = ".".join(str(getattr(WebKit2, f"get_{part}_version")())
                                  for part in ("major", "minor", "micro"))
    except Exception:
        engine_version = "unavailable"
    print("ACP WebKit probe: engine WebKitGTK " + engine_version, flush=True)
    print("ACP WebKit probe: Rain width trial " +
          ("ON (ephemeral WebKit only)" if args.rain_width_trial else "OFF"),
          flush=True)
    print("ACP WebKit probe: Rain touch/no-snap trial " +
          ("ON (ephemeral WebKit only)" if args.rain_touch_trial else "OFF"),
          flush=True)
    print("ACP WebKit probe: Weather flick trial " +
          ("ON (ephemeral WebKit only)" if args.weather_flick_trial else "OFF"),
          flush=True)
    if os.environ.get("WEBKIT_SHOW_FPS") == "1":
        print("ACP WebKit probe: WebKit FPS indicator requested "
              "(if supported by installed build)", flush=True)
    webview.load_uri(url_root + "/" + args.page)
    if args.surface_transition_trial:
        # The normal on-screen ACP nav directly calls ACPSurfaceHost; only
        # F-key requests go through our injected navigate() wrapper. Sample
        # the real host events in either case, but stay idle when nothing moves.
        GLib.timeout_add_seconds(2, periodically_report_surface_layout, webview)
    GLib.timeout_add_seconds(args.seconds, quit_if_running)
    try:
        Gtk.main()
    except KeyboardInterrupt:
        # PyGObject can surface Ctrl+C while unregistering its SIGINT
        # fallback, even after the main loop was already told to quit.
        print("ACP WebKit probe: interrupted by Ctrl+C", flush=True)
    finally:
        # A second Ctrl+C while shutdown() waits on the proxy thread should
        # not cause a traceback or leave the temporary loopback port open.
        prior_sigint = signal.getsignal(signal.SIGINT)
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        try:
            server.shutdown()
            server.server_close()
            worker.join(timeout=2)
            window.destroy()
            print("ACP WebKit probe: bounded session ended; no services changed.",
                  flush=True)
        finally:
            signal.signal(signal.SIGINT, prior_sigint)
    return 0


def main(argv=None):
    args = parse_args(argv)
    if os.geteuid() == 0:
        print("ACP WebKit probe: do not run with sudo.", flush=True)
        return 2
    backend_ok = probe_backend()
    libraries = load_gtk_webkit()
    if args.check:
        print("ACP WebKit probe: readiness " +
              ("PASS" if backend_ok and libraries else "BLOCKED"), flush=True)
        return 0 if backend_ok and libraries else 2
    if not backend_ok or libraries is None:
        print("ACP WebKit probe: display not started; preflight failed.",
              flush=True)
        return 2
    return show_window(args, *libraries)


if __name__ == "__main__":
    sys.exit(main())
