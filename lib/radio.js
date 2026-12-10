/**
 * Radio mode controller.
 *
 * Radio owns the switch between server playback and live streaming. While it is
 * active the station list is the queue, and Radio answers the same transport
 * calls as Player, so PlayerControl can drive either one. Starting any server
 * track makes Player call deactivate(), which returns the deck to server mode.
 */
class Radio {
    /**
     * @param {Object} options
     * @param {SubsonicClient} options.client - Source of the station list.
     * @param {RadioList} options.list - RADIO panel list.
     * @param {RadioStream} options.stream - Live audio source.
     * @param {Player} options.player - Server playback, halted on radio start.
     * @param {TelemetryLog|null} options.telemetry - Shared DATA FEED log.
     * @param {function} options.onModeChanged - Receives true when radio starts.
     * @param {function} options.onStationChanged - Receives the new station.
     * @param {function} options.onTitleChanged - Receives station and title.
     */
    constructor({ client, list, stream, player, telemetry = null, onModeChanged, onStationChanged, onTitleChanged }) {
        this.client = client;
        this.list = list;
        this.stream = stream;
        this.player = player;
        this.telemetry = telemetry;
        this.onModeChanged = onModeChanged || (() => {});
        this.onStationChanged = onStationChanged || (() => {});
        this.onTitleChanged = onTitleChanged || (() => {});
        this.metadata = new RadioMetadata((title) => this.handleTitle(title));
        this.active = false;
        this.supportsPause = false;

        this.stream.onStateChange = (state, details) => this.handleStreamState(state, details);
        this.list.onRefresh = () => this.loadStations();
    }

    async loadStations() {
        const stations = await this.client.getInternetRadioStations();
        if (!stations) {
            this.log("Stations unavailable", { level: "warn" });
            return;
        }

        this.list.setStations(stations);
        this.log(`Stations indexed :: ${this.list.getLength()}`);
    }

    isActive() {
        return this.active;
    }

    getSource() {
        return this.stream;
    }

    isConnecting() {
        return this.active && this.stream.state === "connecting";
    }

    /**
     * Tunes a station by list index, entering radio mode if needed.
     * @param {number} index - Position in the station list.
     */
    playStation(index) {
        const station = this.list.getSong(index);
        if (!station) {
            return;
        }

        const busy = this.stream.state === "playing" || this.stream.state === "connecting";
        if (this.active && busy && index === this.list.getPointer()) {
            return;
        }

        if (!this.active) {
            this.player.halt();
            this.active = true;
            this.onModeChanged(true);
        }

        this.list.setPointer(index);
        this.onStationChanged(station);

        if (!/^https?:\/\//i.test(station.streamUrl)) {
            this.stream.close();
            this.log(`Unsupported stream URL :: ${station.title}`, { level: "warn" });
            return;
        }

        this.log(`Tuning :: ${station.title}`);
        this.player.resumeAudioContextForPlayback();
        this.stream.open(station.streamUrl);
    }

    /** Leaves radio mode. Called before any server track is played. */
    deactivate() {
        if (!this.active) {
            return;
        }

        this.stream.close();
        this.active = false;
        this.log("Radio off :: server playback");
        this.onModeChanged(false);
    }

    handleStreamState(state, details) {
        if (!this.active) {
            return;
        }

        if (state === "playing") {
            this.metadata.start(this.list.getSong(this.list.getPointer()).streamUrl);
            this.log(details.processed
                ? "On air"
                : "On air :: no CORS, FX and visualizers unavailable", { level: details.processed ? "info" : "warn" });
        } else if (state === "stopped") {
            this.metadata.stop();
        } else if (state === "error") {
            this.metadata.stop();
            this.log("Stream failed or ended", { level: "warn" });
        }
    }

    handleTitle(title) {
        const station = this.list.getSong(this.list.getPointer());
        if (!this.active || !station) {
            return;
        }

        this.log(`Now playing :: ${title}`);
        this.onTitleChanged(station, title);
    }

    log(message, options) {
        if (this.telemetry) {
            this.telemetry.emit("RADIO", message, options);
        }
    }

    // ---------------------------------------------------------------------
    // Transport surface shared with Player
    // ---------------------------------------------------------------------

    playSong() {
        this.playStation(this.list.getPointer());
    }

    pauseSong() {
        // Live broadcasts cannot be paused; PlayerControl skips this call.
    }

    stopSong() {
        this.stream.close();
        this.player.suspendAudioContextWhenIdle();
    }

    playNext() {
        this.step(1);
    }

    playPrevious() {
        this.step(-1);
    }

    step(delta) {
        const count = this.list.getLength();
        if (count === 0) {
            return;
        }

        this.playStation((this.list.getPointer() + delta + count) % count);
    }
}
