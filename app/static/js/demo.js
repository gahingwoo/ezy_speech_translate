/* The console in the demo edition (app/core/edition.py): its sermon in place
 * of the microphone. Loaded after admin.js, and only in that edition.
 *
 * Play says the sermon line by line at a speaker's pace: each line goes out
 * a few words at a time, as speech is heard, and then whole, through the same
 * new_transcription the microphone uses, so the listeners see what they
 * would on a Sunday: the line growing, then its translation, and the
 * passage it names. Pause stops after the line being said. Each line can
 * also be said on its own. The server takes nothing else in this edition
 * (app/user/sockets.py), so correcting, adding and importing say so here
 * rather than failing there.
 *
 * Copyright (C) 2025-2026 Ga Hing Woo (Jiaxing Hu)
 * This file is part of EzySpeech, and is free software under the GNU Affero
 * General Public License, version 3 or later. See LICENSE and TRADEMARK.md.
 */
(function () {
    const source = document.getElementById('demoScript');
    if (!source) return;
    const LINES = JSON.parse(source.textContent || '[]');
    const WORDS_EVERY = 320;      // ms between the growing parts of a line
    const BETWEEN_LINES = 1100;   // ms of pause after a line, before the next

    let next = 0;                 // the line Play says next
    let playing = false;          // Play is on: go on to the next line
    let busy = false;             // a line is being said now
    let timer = null;

    // The record button's microphone, as Play and Pause (icons.json's).
    const ICON = {
        play: 'M424.4 214.7L72.4 6.6C43.8-10.3 0 6.1 0 47.9V464c0 37.5 40.7 60.1 72.4 41.3l352-208c31.4-18.5 31.5-64.1 0-82.6z',
        pause: 'M144 479H48c-26.5 0-48-21.5-48-48V79c0-26.5 21.5-48 48-48h96c26.5 0 48 21.5 48 48v352c0 26.5-21.5 48-48 48zm304-48V79c0-26.5-21.5-48-48-48h-96c-26.5 0-48 21.5-48 48v352c0 26.5 21.5 48 48 48h96c26.5 0 48-21.5 48-48z'
    };

    function text(key, fallback) {
        return (typeof t === 'function') ? t(key, fallback) : fallback;
    }

    function esc(s) {
        return String(s).replace(/[&<>"']/g, c => ({
            '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#x27;'
        })[c]);
    }

    function connected() {
        return typeof socket !== 'undefined' && socket && socket.connected;
    }

    /* One line: a few words at a time, then the whole of it. */
    function say(i, done) {
        if (busy || i < 0 || i >= LINES.length) return;
        if (!connected()) {
            showToast(text('disconnected', 'Not connected'), 'warning');
            playing = false;
            render();
            return;
        }
        busy = true;
        render();
        const words = LINES[i].split(' ');
        const temp = 'demo-' + Date.now() + '-' + i;
        const step = words.length > 14 ? 3 : 2;
        let k = 0;
        (function grow() {
            k = Math.min(words.length, k + step);
            const part = words.slice(0, k).join(' ');
            const last = k >= words.length;
            socket.emit('new_transcription', {
                text: part,
                language: 'en',
                timestamp: new Date().toISOString(),
                confidence: 0.98,
                is_final: last,
                temp_id: temp
            });
            if (typeof updateInterimDisplay === 'function') updateInterimDisplay(part, !last);
            if (!last) {
                timer = setTimeout(grow, WORDS_EVERY);
                return;
            }
            busy = false;
            next = i + 1;
            render();
            if (done) done();
        })();
    }

    function playOn() {
        if (!playing) return;
        if (next >= LINES.length) {
            playing = false;
            render();
            showToast(text('demo_done', 'The sermon has finished'), 'success');
            return;
        }
        say(next, function () {
            if (playing) timer = setTimeout(playOn, BETWEEN_LINES);
        });
    }

    function togglePlay() {
        if (playing) {
            playing = false;          // after the line being said
            clearTimeout(busy ? null : timer);
            render();
            return;
        }
        if (next >= LINES.length) next = 0;
        playing = true;
        render();
        if (!busy) playOn();
    }

    function restart() {
        if (!busy) clearTimeout(timer);
        next = 0;
        render();
        if (playing && !busy) playOn();
    }

    function notHere() {
        showToast(text('demo_notHere', 'Not in the demo edition'), 'info');
    }

    /* The record button, the card, and which line is next. */
    function render() {
        const btn = document.getElementById('recordBtn');
        if (btn) {
            const label = btn.querySelector('.pf-v6-c-button__text');
            if (label) {
                label.removeAttribute('data-i18n');
                label.textContent = playing ? text('demo_pause', 'Pause') : text('demo_play', 'Play');
            }
            btn.setAttribute('aria-pressed', playing ? 'true' : 'false');
            const icon = btn.querySelector('.pf-v6-c-button__icon svg');
            if (icon) {
                icon.setAttribute('viewBox', '0 0 448 512');
                icon.innerHTML = '<path d="' + (playing ? ICON.pause : ICON.play) + '"/>';
            }
        }
        const rows = document.querySelectorAll('#demoLines .pf-v6-c-table__tr');
        rows.forEach(function (row, i) {
            const current = i === next && next < LINES.length;
            row.classList.toggle('pf-m-selected', current);
            if (current) row.setAttribute('aria-current', 'step'); else row.removeAttribute('aria-current');
            const say = row.querySelector('button');
            if (say) say.disabled = busy;
        });
        const restartBtn = document.getElementById('demoRestart');
        if (restartBtn) restartBtn.disabled = next === 0;
    }

    function build() {
        // Nothing to hear with: the language and device the microphone used,
        // and the check before starting it.
        const controls = document.querySelector('#hearing .hearing-controls');
        if (controls) controls.hidden = true;
        const preflight = document.getElementById('preflightBtn');
        if (preflight) preflight.hidden = true;

        const hearing = document.getElementById('hearing');
        const section = hearing && hearing.closest('.section');
        if (!section) return;
        const rows = LINES.map(function (line, i) {
            return '<tr class="pf-v6-c-table__tr" role="row">'
                + '<td class="pf-v6-c-table__td pf-m-fit-content" role="cell">' + (i + 1) + '</td>'
                + '<td class="pf-v6-c-table__td" role="cell">' + esc(line) + '</td>'
                + '<td class="pf-v6-c-table__td pf-v6-c-table__action pf-m-nowrap" role="cell">'
                + '<button class="pf-v6-c-button pf-m-plain" type="button" data-line="' + i + '"'
                + ' title="' + esc(text('demo_say', 'Say this line')) + '"'
                + ' aria-label="' + esc(text('demo_say', 'Say this line')) + ' ' + (i + 1) + '">'
                + '<span class="pf-v6-c-button__icon"><svg class="pf-v6-svg" viewBox="0 0 448 512"'
                + ' fill="currentColor" aria-hidden="true" role="img" width="1em" height="1em">'
                + '<path d="' + ICON.play + '"/></svg></span>'
                + '</button></td></tr>';
        }).join('');
        const card = document.createElement('div');
        card.className = 'section';
        card.innerHTML =
            '<div class="pf-v6-c-card" id="demo">'
            + '<div class="pf-v6-c-card__header"><div class="pf-v6-c-card__actions pf-m-no-offset">'
            + '<button class="pf-v6-c-button pf-m-secondary" type="button" id="demoRestart">'
            + '<span class="pf-v6-c-button__text">' + esc(text('demo_restart', 'Start again')) + '</span>'
            + '</button></div>'
            + '<div class="pf-v6-c-card__title"><h2 class="pf-v6-c-card__title-text">'
            + esc(text('demo_title', 'Demo sermon')) + '</h2></div></div>'
            + '<div class="pf-v6-c-card__body">'
            + '<p class="meta">' + esc(text('demo_help', '')) + '</p>'
            + '<table class="pf-v6-c-table pf-m-compact" role="grid" aria-label="'
            + esc(text('demo_title', 'Demo sermon')) + '">'
            + '<tbody class="pf-v6-c-table__tbody" role="rowgroup" id="demoLines">' + rows + '</tbody>'
            + '</table></div></div>';
        section.after(card);
        card.addEventListener('click', function (e) {
            const say1 = e.target.closest('button[data-line]');
            if (say1) {
                say(Number(say1.dataset.line));
                return;
            }
            if (e.target.closest('#demoRestart')) restart();
        });
        render();
    }

    // What admin.js does with the microphone and with lines, in this edition.
    window.toggleRecording = togglePlay;
    window.updateRecordButton = render;
    window.addNewItem = notHere;
    window.saveCorrection = notHere;
    window.handleImportFile = function (event) {
        if (event && event.target) event.target.value = '';
        notHere();
    };

    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', build);
    else build();
    // The page's own language can change after it loads: say the card again.
    document.addEventListener('displaylanguagechange', function () {
        const old = document.querySelector('#demo');
        if (old) old.closest('.section').remove();
        build();
    });
})();
