<?php
// Which course modules are watched.
//
// Most of the activities being watched belong to core — h5pactivity, page,
// url. Storing the flag here rather than adding a field to their settings
// forms is what keeps this an integration instead of a fork we have to carry.

namespace local_kaiproctor;

defined('MOODLE_INTERNAL') || die();

class monitored {

    /** Module types this plugin knows how to watch. */
    // kaivideo is ours and leads the list: its player is a plain <video>
    // element, which the attention monitor drives with no adapter at all.
    //
    // kaiiv is the same kind of player for the same reason — it was forked out
    // of its iframe precisely so that this could watch it — and was missing
    // from this list, which made every kaiiv activity impossible to monitor
    // however it was configured. Its backend publishes window.KAIVIDEO just as
    // kaivideo's does, so video_adapter.js needs nothing new.
    const SUPPORTED = ['kaivideo', 'kaiiv', 'h5pactivity', 'page', 'resource', 'url'];

    public static function is_monitored(int $cmid): bool {
        global $DB;

        return $DB->record_exists('local_kaiproctor_monitored', ['cmid' => $cmid, 'enabled' => 1]);
    }

    public static function set(int $cmid, bool $enabled): void {
        global $DB;

        $existing = $DB->get_record('local_kaiproctor_monitored', ['cmid' => $cmid]);
        if ($existing) {
            $DB->update_record('local_kaiproctor_monitored', (object) [
                'id' => $existing->id,
                'enabled' => $enabled ? 1 : 0,
                'timemodified' => time(),
            ]);
            return;
        }

        $DB->insert_record('local_kaiproctor_monitored', (object) [
            'cmid' => $cmid,
            'enabled' => $enabled ? 1 : 0,
            'timemodified' => time(),
        ]);
    }

    public static function is_supported(string $modname): bool {
        return in_array($modname, self::SUPPORTED, true);
    }
}
