/**
 * EarnPK Pro — Daylight Motion Engine (v5)
 * Native 120Hz scrolling (zero wheel hijacking!), GPU spring animations,
 * click ripples, odometer counters, floating payout pops, and confetti.
 */
(function () {
    'use strict';

    var prefersReduced = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;

    // Guarantee body scroll is never stuck locked after resize or history nav
    function unlockScrollSafety() {
        if (document.querySelector('.sidebar.open, .adm-sb.open')) return;
        document.body.style.overflow = '';
        document.documentElement.style.overflow = '';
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
            var eased = 1 - Math.pow(1 - p, 4);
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
            { id: 'scDailyEarn', dec: 0 }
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

    /** Expanding light ripple on tactile cards & buttons */
    function initRipples() {
        if (prefersReduced) return;
        document.addEventListener('pointerdown', function (e) {
            var target = e.target.closest('.btn-main, .c-btn, .chip, .amt-btn, .selection-btn, .bento-tile, .top-pill, .dock-item, .hero-cta');
            if (!target || target.disabled) return;
            target.classList.add('epk-pressed');

            var rect = target.getBoundingClientRect();
            var ripple = document.createElement('span');
            ripple.className = 'epk-ripple';
            var size = Math.max(rect.width, rect.height) * 1.4;
            ripple.style.width = ripple.style.height = size + 'px';
            ripple.style.left = (e.clientX - rect.left - size / 2) + 'px';
            ripple.style.top = (e.clientY - rect.top - size / 2) + 'px';
            if (getComputedStyle(target).position === 'static') {
                target.style.position = 'relative';
            }
            target.appendChild(ripple);
            setTimeout(function () { if (ripple.parentNode) ripple.parentNode.removeChild(ripple); }, 550);
        }, { passive: true });

        ['pointerup', 'pointercancel', 'pointerleave'].forEach(function (evt) {
            document.addEventListener(evt, function () {
                document.querySelectorAll('.epk-pressed').forEach(function (el) {
                    el.classList.remove('epk-pressed');
                });
            }, { passive: true });
        });
    }

    /** Calm spring entrance without hiding content on failure */
    function runEntrance() {
        if (prefersReduced || typeof window.gsap === 'undefined') return;
        try {
            var hero = document.querySelectorAll('.epk-stagger, .wealth-hero, .wg-stage-card, .auth-card');
            if (hero.length) {
                window.gsap.from(hero, {
                    y: 16,
                    opacity: 0.02,
                    duration: 0.48,
                    stagger: 0.06,
                    ease: 'power3.out',
                    clearProps: 'transform,opacity'
                });
            }
            var tiles = document.querySelectorAll('.bento-tile, .kpi-card, .af-card, .hiw-row, .stat-box, .cr-match-card');
            if (tiles.length) {
                window.gsap.from(tiles, {
                    y: 12,
                    scale: 0.985,
                    duration: 0.42,
                    stagger: { amount: 0.24 },
                    ease: 'back.out(1.2)',
                    clearProps: 'transform'
                });
            }
        } catch (e) {}
    }

    function animateSection(sectionEl) {
        if (!sectionEl || prefersReduced || typeof window.gsap === 'undefined') return;
        try {
            window.gsap.fromTo(
                sectionEl,
                { y: 12, opacity: 0.25 },
                { y: 0, opacity: 1, duration: 0.32, ease: 'power3.out', clearProps: 'transform,opacity' }
            );
        } catch (e) {}
    }

    /** Floating payout pop (+₹40) */
    function floatPayout(text, color) {
        if (prefersReduced) return;
        var el = document.createElement('div');
        el.className = 'epk-float-pop';
        el.textContent = text;
        if (color) el.style.color = color;
        document.body.appendChild(el);
        setTimeout(function () { if (el.parentNode) el.parentNode.removeChild(el); }, 1500);
    }

    /** Multi-shape confetti burst */
    function burstConfetti(targetEl) {
        if (prefersReduced) return;
        var host = targetEl || document.body;
        var wrap = document.createElement('div');
        wrap.className = 'epk-burst-layer';
        var palette = ['#1D4ED8', '#059669', '#D97706', '#7C3AED', '#DC2626', '#0EA5E9'];
        for (var i = 0; i < 48; i++) {
            var piece = document.createElement('span');
            piece.className = 'epk-burst-piece';
            var w = 6 + Math.random() * 6;
            piece.style.width = w + 'px';
            piece.style.height = (Math.random() > 0.5 ? w : w * 0.55) + 'px';
            piece.style.borderRadius = Math.random() > 0.5 ? '50%' : '2px';
            piece.style.left = (15 + Math.random() * 70) + '%';
            piece.style.top = (20 + Math.random() * 20) + '%';
            piece.style.background = palette[i % palette.length];
            piece.style.setProperty('--tx', ((Math.random() - 0.5) * 340).toFixed(0) + 'px');
            piece.style.setProperty('--ty', (-120 - Math.random() * 190).toFixed(0) + 'px');
            piece.style.setProperty('--rot', (Math.random() * 720 - 360).toFixed(0) + 'deg');
            piece.style.animationDelay = (Math.random() * 160).toFixed(0) + 'ms';
            wrap.appendChild(piece);
        }
        host.appendChild(wrap);
        setTimeout(function () { if (wrap.parentNode) wrap.parentNode.removeChild(wrap); }, 1500);
    }

    function boot() {
        unlockScrollSafety();
        initRipples();
        watchLiveBalances();
        runEntrance();
        window.addEventListener('resize', unlockScrollSafety, { passive: true });
        window.addEventListener('pageshow', unlockScrollSafety, { passive: true });
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', boot);
    } else {
        boot();
    }

    window.EarnPKMotion = {
        animateSection: animateSection,
        animateValue: animateValue,
        pauseScroll: function () {}, // No-op: native scrolling stays unlocked
        burstConfetti: burstConfetti,
        floatPayout: floatPayout,
        reduced: prefersReduced
    };
})();
