/**
 * Now-playing titles for radio stations.
 *
 * The browser's media element does not expose in-stream (ICY) metadata, so this
 * polls the Icecast status page (/status-json.xsl) on the station's own server.
 * Stations without a readable status page are simply left without titles.
 */
class RadioMetadata {
    /**
     * @param {function} onTitle - Receives the new title when it changes.
     * @param {Object} [options]
     * @param {number} [options.intervalMs] - Delay between polls.
     * @param {number} [options.timeoutMs] - Limit for one status request.
     */
    constructor(onTitle, options = {}) {
        this.onTitle = onTitle;
        this.intervalMs = options.intervalMs || 10000;
        this.timeoutMs = options.timeoutMs || 5000;
        this.maxFailures = 3;

        this.streamUrl = null;
        this.title = "";
        this.failures = 0;
        this.timer = null;
        this.request = null;
    }

    /**
     * Starts polling for a station. Calling it again for the same station keeps
     * the current schedule.
     * @param {string} streamUrl - Station stream URL.
     */
    start(streamUrl) {
        if (streamUrl === this.streamUrl) {
            return;
        }

        this.stop();
        this.streamUrl = streamUrl;
        this.poll();
    }

    stop() {
        clearTimeout(this.timer);
        this.timer = null;
        if (this.request) {
            this.request.abort();
            this.request = null;
        }
        this.streamUrl = null;
        this.title = "";
        this.failures = 0;
    }

    async poll() {
        const streamUrl = this.streamUrl;
        const request = new AbortController();
        const timeout = setTimeout(() => request.abort(), this.timeoutMs);
        this.request = request;
        let title = null;

        try {
            const stream = new URL(streamUrl);
            const response = await fetch(this.getStatusUrl(stream), {
                cache: "no-store",
                signal: request.signal
            });
            // Some servers answer any path with the audio stream itself, so
            // the body is only read when it is declared as JSON.
            const type = response.headers.get("content-type") || "";
            if (response.ok && type.includes("json")) {
                title = this.findTitle(await response.json(), stream);
            }
        } catch (error) {
            // No status page, no CORS, timeout, or malformed JSON.
        }

        clearTimeout(timeout);
        request.abort(); // Closes the connection if the body was not read.

        // The station changed while this request was in flight.
        if (streamUrl !== this.streamUrl || request !== this.request) {
            return;
        }
        this.request = null;

        if (title === null) {
            this.failures++;
        } else {
            this.failures = 0;
            if (title && title !== this.title) {
                this.title = title;
                this.onTitle(title);
            }
        }

        if (this.failures < this.maxFailures) {
            this.timer = setTimeout(() => this.poll(), this.intervalMs);
        }
    }

    /**
     * Icecast publishes its status at the root of the server. The optional Neon
     * Deck server relays some stations, and publishes the status of each one
     * next to its stream with the same signed query.
     * @param {URL} stream - Station stream URL.
     * @returns {URL} Status page URL.
     */
    getStatusUrl(stream) {
        const relayed = /\/radio\/\d+\/live$/.test(stream.pathname) && stream.searchParams.has("sig");
        return relayed
            ? new URL(`status-json.xsl${stream.search}`, stream)
            : new URL("/status-json.xsl", stream.origin);
    }

    /**
     * Picks the title of the mount that matches the station URL. Icecast reports
     * one source as an object and several as an array.
     * @param {Object} status - Parsed status-json.xsl document.
     * @param {URL} stream - Station stream URL.
     * @returns {string|null} Title, "" when untitled, or null when not found.
     */
    findTitle(status, stream) {
        const sources = [].concat(status?.icestats?.source || []);
        // Only the path is compared: listenurl often carries an internal host.
        const source = sources.find((candidate) => {
            try {
                return new URL(candidate.listenurl).pathname === stream.pathname;
            } catch (error) {
                return false;
            }
        });

        if (!source) {
            return null;
        }

        return [source.artist, source.title].filter(Boolean).join(" - ").trim();
    }
}
