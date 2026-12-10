/**
 * Live stream audio source for internet radio.
 *
 * p5.SoundFile downloads and decodes a whole file before playing, which never
 * finishes with an endless Icecast-style stream. RadioStream plays the stream
 * through an HTMLAudioElement instead, and exposes the few p5.SoundFile
 * methods that AudioEffects uses (connect, disconnect, setVolume, pan, rate),
 * so filters, reverb, and visualizers work on radio audio too.
 *
 * Web Audio can only process a cross-origin stream when the station sends CORS
 * headers. When it does not, the stream is retried without them: it is audible
 * and the volume slider works, but FX, balance, and visualizers cannot reach it.
 */
class RadioStream {
    constructor() {
        const context = getAudioContext();

        this.context = context;
        // Persistent nodes: station changes swap only the media element behind
        // them, so the FX routing built by AudioEffects stays valid.
        this.volumeNode = context.createGain();
        this.panner = typeof context.createStereoPanner === "function" ? context.createStereoPanner() : null;
        if (this.panner) {
            this.volumeNode.connect(this.panner);
        }
        this.outputNode = this.panner || this.volumeNode;

        this.audio = null;
        this.sourceNode = null;
        this.volume = 1;
        this.processed = true;
        this.state = "stopped"; // stopped | connecting | playing | error
        this.generation = 0; // Invalidates events from replaced media elements.
        this.onStateChange = null;
    }

    /**
     * Connects to a station, replacing any current connection.
     * @param {string} url - Direct stream URL.
     */
    open(url) {
        this.close();
        this.start(url, true);
    }

    /**
     * Creates one media element for a connection attempt.
     * @param {string} url - Direct stream URL.
     * @param {boolean} withCors - True to route the audio through Web Audio.
     */
    start(url, withCors) {
        const generation = ++this.generation;
        const audio = new Audio();
        let started = false;
        let failed = false;

        const fail = (error) => {
            if (generation !== this.generation || failed) {
                return;
            }
            failed = true;
            this.releaseElement();

            const blockedByBrowser = error && error.name === "NotAllowedError";
            if (withCors && !started && !blockedByBrowser) {
                this.start(url, false);
                return;
            }

            this.setState("error");
        };

        this.audio = audio;
        this.processed = withCors;
        audio.preload = "none";

        if (withCors) {
            audio.crossOrigin = "anonymous";
        }

        audio.addEventListener("playing", () => {
            if (generation === this.generation) {
                started = true;
                this.setState("playing");
            }
        });
        audio.addEventListener("waiting", () => {
            if (generation === this.generation) {
                this.setState("connecting");
            }
        });
        audio.addEventListener("error", () => fail(audio.error));
        audio.addEventListener("ended", () => fail(null));

        this.setState("connecting");

        try {
            audio.src = url;
            if (withCors) {
                this.sourceNode = this.context.createMediaElementSource(audio);
                this.sourceNode.connect(this.volumeNode);
            } else {
                audio.volume = this.getElementVolume();
            }

            const playResult = audio.play();
            if (playResult && typeof playResult.catch === "function") {
                playResult.catch(fail);
            }
        } catch (error) {
            fail(error);
        }
    }

    /**
     * Drops the network connection. A live stream cannot be paused, so playing
     * again opens a new connection at the current point of the broadcast.
     */
    close() {
        this.generation++;
        this.releaseElement();
        this.setState("stopped");
    }

    releaseElement() {
        if (this.sourceNode) {
            try {
                this.sourceNode.disconnect();
            } catch (error) {
                // Already disconnected.
            }
            this.sourceNode = null;
        }

        if (this.audio) {
            // Removing the source and reloading makes the browser close the
            // socket instead of buffering the stream in the background.
            this.audio.pause();
            this.audio.removeAttribute("src");
            this.audio.load();
            this.audio = null;
        }
    }

    setState(state) {
        if (this.state === state) {
            return;
        }

        this.state = state;
        if (this.onStateChange) {
            this.onStateChange(state, { processed: this.processed });
        }
    }

    isPlaying() {
        return this.state === "playing";
    }

    // ---------------------------------------------------------------------
    // p5.SoundFile-compatible surface used by AudioEffects and p5.Reverb
    // ---------------------------------------------------------------------

    connect(unit) {
        const target = unit || p5.soundOut.input;
        this.outputNode.connect(target.input ? target.input : target);
    }

    disconnect() {
        this.outputNode.disconnect();
    }

    setVolume(volume, rampSeconds = 0) {
        this.volume = volume;
        const now = this.context.currentTime;
        this.volumeNode.gain.cancelScheduledValues(now);
        this.volumeNode.gain.setValueAtTime(this.volumeNode.gain.value, now);
        this.volumeNode.gain.linearRampToValueAtTime(volume, now + rampSeconds);

        if (this.audio && !this.processed) {
            this.audio.volume = this.getElementVolume();
        }
    }

    getElementVolume() {
        return Math.max(0, Math.min(1, this.volume));
    }

    pan(value) {
        if (this.panner) {
            this.panner.pan.value = value;
        }
    }

    rate() {
        // Playback speed does not apply to a live broadcast.
    }
}
