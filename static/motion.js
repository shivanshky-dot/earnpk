/**
 * EarnPK Pro — 60fps Motion & Tactile Interaction Engine
 * GSAP + Lenis accelerated transitions, smooth balance interpolation,
 * pointer metallic sheen, press detents, and reduced-motion fallbacks.
 */
(function () {
    'use strict';

    var prefersReduced = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    var isTouch = window.matchMedia && window.matchMedia('(hover: none)').matches;
    var lenisInstance = null;

    function initLenis() {
        if (prefersReduced || isTouch || typeof window.Lenis === 'undefined') return;
        // Use native momentum scrolling on touch devices; smooth wheel on desktop
        try {
            lenisInstance = new window.Lenis({
                duration: 1.05,
                easing: function (t) { return Math.min(1, 1.001 - Math.pow(2, -10 * t)); },
                smoothWheel: true,
                wheelMultiplier: 0.95,
                touchMultiplier: 1.2
            });
            if (typeof window.gsap !== 'undefined') {
                window.gsap.ticker.add(function (time) {
                    if (lenisInstance) lenisInstance.raf(time * 1000);
                });
                window.gsap.ticker.lagSmoothing(0);
            } else {
                function raf(time) {
                    if (lenisInstance) lenisInstance.raf(time);
                    requestAnimationFrame(raf);
                }
                requestAnimationFrame(raf);
            }
        } catch (e) {
            lenisInstance = null;
        }
    }

    function pauseScroll(paused) {
        if (!lenisInstance) return;
        if (paused) lenisInstance.stop();
        else lenisInstance.start();
    }

    /** Smoothly animate numeric currency/stat changes inside an element */
    function animateValue(el, toVal, decimals) {
        if (!el) return;
        var target = parseFloat(String(toVal).replace(/[^0-9.\-]/g, ''));
        if (!isFinite(target)) return;
        if (prefersReduced) {
            el.textContent = decimals > 0 ? target.toFixed(decimals) : Math.round(target).toString();
            return;
        }
        var current = parseFloat(String(el.dataset.lastNum || el.textContent).replace(/[^0-9.\-]/g, ''));
        if (!isFinite(current)) current = target;
        if (Math.abs(current - target) < 0.005) {
            el.dataset.lastNum = target;
            return;
        }
        if (el._epkAnimId) cancelAnimationFrame(el._epkAnimId);
        var start = performance.now();
        var dur = 520;
        el.dataset.epkAnimating = '1';

        function step(now) {
            var p = Math.min(1, (now - start) / dur);
            var eased = 1 - Math.pow(1 - p, 4); // Expo out
            var val = current + (target - current) * eased;
            el.dataset.lastNum = val;
            el.textContent = decimals > 0 ? val.toFixed(decimals) : Math.round(val).toString();
            if (p < 1) {
                el._epkAnimId = requestAnimationFrame(step);
            } else {
                el.dataset.lastNum = target;
                el.textContent = decimals > 0 ? target.toFixed(decimals) : Math.round(target).toString();
                delete el.dataset.epkAnimating;
            }
        }
        el._epkAnimId = requestAnimationFrame(step);
    }

    function watchLiveBalances() {
        var ids = [
            { id: 'heroBalance', dec: 2 },
            { id: 'sbBalance', dec: 2 },
            { id: 'topBalance', dec: 2 },
            { id: 'wBalance', dec: 2 },
            { id: 'crBalance', dec: 2 },
            { id: 'balNum', dec: 0 },
            { id: 'scTotalEarned', dec: 0 },
            { id: 'scDailyEarn', dec: 0 },
            { id: 'statProfit', dec: 0 }
        ];
        ids.forEach(function (cfg) {
            var el = document.getElementById(cfg.id);
            if (!el) return;
            el.dataset.lastNum = String(el.textContent).replace(/[^0-9.\-]/g, '');
            if (typeof MutationObserver === 'undefined') return;
            var obs = new MutationObserver(function () {
                if (el.dataset.epkAnimating) return;
                var nextRaw = String(el.textContent).trim();
                var parsed = parseFloat(nextRaw.replace(/[^0-9.\-]/g, ''));
                var prev = parseFloat(el.dataset.lastNum || 'NaN');
                if (isFinite(parsed) && isFinite(prev) && Math.abs(parsed - prev) > 0.01 && !/[₹+]/.test(nextRaw)) {
                    obs.disconnect();
                    animateValue(el, parsed, cfg.dec);
                    obs.observe(el, { childList: true, characterData: true, subtree: true });
                }
            });
            obs.observe(el, { childList: true, characterData: true, subtree: true });
        });
    }

    /** Subtle pointer-following specular sheen on sovereign wallet cards and interactive slabs */
    function initPointerSheen() {
        if (isTouch || prefersReduced) return;
        var slabs = document.querySelectorAll('.ultra-wallet-card, .mega-cricket-banner, .mega-deposit-card, .round-card, .live-scoreboard, .ac-profit-hero, .hero-banner');
        slabs.forEach(function (slab) {
            slab.addEventListener('mousemove', function (e) {
                var r = slab.getBoundingClientRect();
                var x = ((e.clientX - r.left) / r.width) * 100;
                var y = ((e.clientY - r.top) / r.height) * 100;
                slab.style.setProperty('--mx', x.toFixed(1) + '%');
                slab.style.setProperty('--my', y.toFixed(1) + '%');
            }, { passive: true });
        });
    }

    /** Tactile pointer press detent across primary controls */
    function initPressDetents() {
        if (prefersReduced) return;
        var sel = '.btn-main, .uwc-btn, .qa-card, .c-btn, .chip, .selection-btn, .amt-btn, .btn-primary, .pdc-claim-btn, .prc-btn, .mcb-cta-btn, .sb-withdraw-btn, .adm-nav-item, .sb-nav-item, .dock-item, .act-btn';
        document.addEventListener('pointerdown', function (e) {
            var target = e.target.closest(sel);
            if (!target || target.disabled) return;
            target.classList.add('epk-pressed');
        }, { passive: true });

        ['pointerup', 'pointercancel', 'pointerleave'].forEach(function (evt) {
            document.addEventListener(evt, function () {
                document.querySelectorAll('.epk-pressed').forEach(function (el) {
                    el.classList.remove('epk-pressed');
                });
            }, { passive: true });
        });
    }

    /** Initial calm staggered entrance — elements remain visible even if script skips */
    function runEntrance() {
        if (prefersReduced || typeof window.gsap === 'undefined') return;
        var targets = document.querySelectorAll('.epk-stagger, .auth-form-wrap, .ultra-wallet-card, .round-card, .hero-banner, .live-scoreboard, .ac-profit-hero');
        if (!targets.length) return;
        try {
            window.gsap.from(targets, {
                y: 12,
                opacity: 0.01,
                duration: 0.36,
                stagger: 0.045,
                ease: 'power3.out',
                clearProps: 'transform,opacity'
            });
            var gridItems = document.querySelectorAll('.qa-card, .ps-card, .stat-box, .ac-stat-card, .af-item, .hiw-step, .tier-item');
            if (gridItems.length) {
                window.gsap.from(gridItems, {
                    y: 10,
                    scale: 0.985,
                    duration: 0.32,
                    stagger: { amount: 0.22 },
                    ease: 'power2.out',
                    clearProps: 'transform'
                });
            }
        } catch (e) {}
    }

    /** Animate newly activated sections or dynamically rendered lists */
    function animateSection(sectionEl) {
        if (!sectionEl || prefersReduced || typeof window.gsap === 'undefined') return;
        try {
            window.gsap.fromTo(
                sectionEl,
                { y: 10, opacity: 0.35 },
                { y: 0, opacity: 1, duration: 0.26, ease: 'power3.out', clearProps: 'transform,opacity' }
            );
        } catch (e) {}
    }

    /** Celebration burst on reward claim / win */
    function burstConfetti(targetEl) {
        if (prefersReduced) return;
        var host = targetEl || document.body;
        var wrap = document.createElement('div');
        wrap.className = 'epk-burst-layer';
        var palette = ['#E5B84B', '#10B981', '#38BDF8', '#F3CF6D', '#F43F5E'];
        for (var i = 0; i < 42; i++) {
            var piece = document.createElement('span');
            piece.className = 'epk-burst-piece';
            piece.style.left = (15 + Math.random() * 70) + '%';
            piece.style.top = (25 + Math.random() * 20) + '%';
            piece.style.background = palette[i % palette.length];
            piece.style.setProperty('--tx', ((Math.random() - 0.5) * 320).toFixed(0) + 'px');
            piece.style.setProperty('--ty', (-120 - Math.random() * 180).toFixed(0) + 'px');
            piece.style.setProperty('--rot', (Math.random() * 540 - 270).toFixed(0) + 'deg');
            piece.style.animationDelay = (Math.random() * 140).toFixed(0) + 'ms';
            wrap.appendChild(piece);
        }
        host.appendChild(wrap);
        setTimeout(function () { if (wrap.parentNode) wrap.parentNode.removeChild(wrap); }, 1400);
    }

    function boot() {
        initLenis();
        initPointerSheen();
        initPressDetents();
        watchLiveBalances();
        runEntrance();
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', boot);
    } else {
        boot();
    }

    window.EarnPKMotion = {
        animateSection: animateSection,
        animateValue: animateValue,
        pauseScroll: pauseScroll,
        burstConfetti: burstConfetti,
        reduced: prefersReduced
    };
})();
