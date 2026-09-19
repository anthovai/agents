// Booting the forked player.
//
// Import order in this file is load-bearing, and it is the first thing to
// check if the page fails with "cannot read property jQuery of undefined".
//
// The forked modules read a bare global `H5P` in their own top-level
// statements — `const $ = H5P.jQuery;` is the first line of
// interactive-video.js — which runs when the module is evaluated, not when
// anything is called. So './h5pcompat' has to be imported before any of
// './iv/*', because that is what puts H5P on window.
//
// ES module imports are evaluated in the order they are written, so the order
// below is the guarantee. Moving the h5pcompat line down, or letting a tool
// sort these alphabetically, breaks the player at load with a message that
// points at the fork rather than at the reordering.
import './h5pcompat';

// Imported for its effect on jQuery, not for anything it returns: it puts
// .slider on $.fn, which is what the forked code builds its seekbar with.
// Left out, the seekbar throws when the video loads — caught by the shim's
// dispatcher, so the player still runs and the bar simply does not respond,
// which is the kind of half-working nobody files a bug about.
import 'jqueryui';

import InteractiveVideo from './iv/interactive-video';
import Interaction from './iv/interaction';
import {register as registerInteractions} from './interactions';

import $ from 'jquery';
import Ajax from 'core/ajax';
import Str from 'core/str';
import Log from 'core/log';
import Beacon from 'local_kaiproctor/beacon';

const H5P = window.H5P;

// The two names the fork registers itself under and then reads back. Upstream
// this happens in its own entry point; here it happens once, here, and
// tests/check_fork.py fails the build if it stops happening.
H5P.InteractiveVideo = InteractiveVideo;
H5P.InteractiveVideoInteraction = Interaction;

/** How often the playhead position is sent while playing. */
const REPORT_EVERY_MS = 15000;

/** Strings the interactions need. Fetched once, before anything is drawn. */
const STRING_KEYS = [
    'correct', 'wrong', 'tryagain', 'continue', 'submitanswer', 'youranswer',
    'istrue', 'isfalse', 'pickatleastone', 'unsupportedtype',
    'error:notsaved', 'play', 'pause', 'back10',
];

/**
 * One activity on one page.
 */
class Player {

    /**
     * @param {Object} config from view.php
     * @param {Object} strings resolved
     */
    constructor(config, strings) {
        this.config = config;
        this.strings = strings;
        this.root = document.querySelector('[data-region="kaiiv"]');
        this.stage = this.root && this.root.querySelector('[data-region="stage"]');
        this.lastReported = 0;
        this.finished = false;
    }

    /**
     * Build the player and put it on the page.
     */
    start() {
        if (!this.stage) {
            // The engine was unreachable and view.php rendered the failure
            // instead of the video. Nothing to do, and nothing to report:
            // the page already says what happened.
            return;
        }

        registerInteractions(H5P, {
            strings: this.strings,
            submit: (interactionid, response) => this.submit(interactionid, response),
        });

        this.instance = new H5P.InteractiveVideo(this.params(), this.config.cmid, {});

        this.instance.attach($(this.stage));
        this.root.setAttribute('data-state', 'ready');

        this.watchPlayhead();
        this.resume();
    }

    /**
     * Our config, in the shape the fork expects.
     *
     * The fork reads params.interactiveVideo, which is H5P's content format.
     * Rather than change 4,200 lines to read ours, the mapping happens here —
     * which also keeps the diff against upstream readable, and is the whole
     * reason this function is longer than it looks like it should be.
     *
     * @returns {Object}
     */
    params() {
        return {
            interactiveVideo: {
                video: {
                    // Handed straight to the shim's H5P.Video, which hands it
                    // to our own backend. The fork never looks inside it.
                    files: [this.config],
                    startScreenOptions: {
                        title: this.config.title,
                        hideStartTitle: !this.config.posterstart,
                    },
                },
                assets: {
                    interactions: (this.config.items || []).map(
                        (item) => this.asInteraction(item)),
                    bookmarks: (this.config.bookmarks || []).map((mark) => ({
                        time: mark.at,
                        label: mark.label,
                    })),
                    endscreens: [],
                },
                summary: {},
            },
            override: {
                // Upstream's own skip prevention, switched on to match our
                // setting. It is a convenience, not the rule: the rule is on
                // the server, where a learner cannot reach it. Setting it here
                // means the seekbar behaves the way the activity does rather
                // than letting a learner drag to a point the server will
                // immediately drag them back from.
                preventSkippingMode: this.config.mustanswer ? 'both' : 'none',
                showRewind10: true,
                showBookmarksmenuOnLoad: false,
            },
            l10n: {
                play: this.strings.play,
                pause: this.strings.pause,
                interaction: this.strings.continue,
            },
        };
    }

    /**
     * One of our items, as one of the fork's interactions.
     *
     * @param {Object} item
     * @returns {Object}
     */
    asInteraction(item) {
        return {
            duration: {
                from: item.start,
                // A question that pauses ends when it is answered, not when a
                // clock runs out, so its window is a moment rather than a
                // span. Given a hair of width because the fork treats
                // from === to as an interaction that is never on screen.
                to: item.pauses ? item.start + 0.01 : item.end,
            },
            x: item.x,
            y: item.y,
            width: item.width,
            height: item.height,
            pause: item.pauses,
            displayType: item.display,
            label: item.label,
            // Marked questions are posters whatever the row says. A question
            // the learner can decline to open is not a question the video can
            // refuse to continue past, and displayType is an authoring
            // convenience rather than a licence to skip an assessment.
            ...(item.graded && item.pauses ? {displayType: 'poster'} : {}),
            action: {
                library: 'H5P.KaiivInteraction 1.0',
                params: {item: item},
            },
        };
    }

    /**
     * Send one answer to be marked.
     *
     * @param {Number} interactionid
     * @param {*} response
     * @returns {Promise} the verdict
     */
    submit(interactionid, response) {
        return Ajax.call([{
            methodname: 'mod_kaiiv_answer',
            args: {
                cmid: this.config.cmid,
                interactionid: interactionid,
                response: JSON.stringify(response),
            },
        }])[0].then((reply) => ({
            ok: reply.ok,
            error: reply.error,
            correct: reply.correct,
            revealed: reply.revealed,
            mayretry: reply.mayretry,
            attempts: reply.attempts,
            // Decoded here rather than in each renderer. The shape varies by
            // type and none of the renderers should be parsing transport.
            answers: reply.answers ? JSON.parse(reply.answers) : [],
            feedback: reply.feedback,
        })).catch((error) => {
            Log.error('kaiiv: answer call failed', error);
            return {ok: false, error: 'unreachable', correct: false,
                revealed: false, mayretry: true, attempts: 0,
                answers: [], feedback: ''};
        });
    }

    /**
     * Report where the playhead is, periodically and on the way out.
     */
    watchPlayhead() {
        this.instance.on('stateUpdate', () => {
            if (Date.now() - this.lastReported >= REPORT_EVERY_MS) {
                this.report(false, false);
            }
        });

        this.instance.on('stateChange', (event) => {
            if (event.data === H5P.Video.ENDED) {
                this.finished = true;
                this.report(true, false);
            }
        });

        // Both events, because neither fires reliably alone: pagehide is
        // skipped when a mobile browser is backgrounded and killed, and
        // visibilitychange does not fire on some desktop navigations.
        //
        // Sending twice is harmless — the server keeps the furthest point
        // reached, not the last one reported — and that is the only reason
        // neither of these has to know about the other.
        document.addEventListener('visibilitychange', () => {
            if (document.visibilityState === 'hidden') {
                this.report(this.finished, true);
            }
        });
        window.addEventListener('pagehide', () => {
            this.report(this.finished, true);
        });
    }

    /**
     * @param {Boolean} finished
     * @param {Boolean} leaving whether the page is going away, in which case
     *        an ordinary request would be cancelled before it left
     */
    report(finished, leaving) {
        const args = {
            cmid: this.config.cmid,
            position: this.instance.video
                ? this.instance.video.getCurrentTime() : 0,
            finished: !!finished,
        };
        this.lastReported = Date.now();

        if (leaving && Beacon.send('mod_kaiiv_record_progress', args)) {
            return;
        }

        Ajax.call([{
            methodname: 'mod_kaiiv_record_progress',
            args: args,
        }])[0].catch(() => {
            // Progress is advisory — the grade comes from the answers — so a
            // failure here must not interrupt the lesson.
            return null;
        });
    }

    /**
     * Put the playhead back where the learner left it.
     */
    resume() {
        // Below this, resuming is worse than not: it skips an opening the
        // learner has barely seen, in exchange for saving them a few seconds.
        if (this.config.resumeat > 5) {
            this.instance.on('ready', () => {
                this.instance.video.seek(this.config.resumeat);
            });
        }
    }
}

export const init = (config) => {
    Str.get_strings(STRING_KEYS.map((key) => ({
        key: key, component: 'mod_kaiiv',
    }))).then((resolved) => {
        const strings = {};
        STRING_KEYS.forEach((key, index) => {
            // The colon in error:notsaved is not usable as a property name in
            // the renderers, so the prefix is dropped here rather than in ten
            // call sites.
            strings[key.replace('error:', '')] = resolved[index];
        });

        // Renamed rather than aliased to another string. `continue` is a
        // reserved word and reads badly as a property; `unsupportedtype` is
        // shortened only for the call sites.
        strings.continuelabel = strings.continue;
        strings.unsupported = strings.unsupportedtype;

        new Player(config, strings).start();
        return null;
    }).catch((error) => {
        Log.error('kaiiv: could not start the player', error);
    });
};
