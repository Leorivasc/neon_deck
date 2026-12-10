/**
 * Station list for the RADIO panel.
 *
 * It extends PlayList so the radio view shares the queue's look and widgets
 * (toolbar, rows, scrollbar, wheel, panel fitting). Stations act as the radio
 * mode "queue", but they are server data: they are never edited or persisted.
 */
class RadioList extends PlayList {
    constructor(x, y, w, h) {
        super(x, y, w, h);
        this.pointer = -1; // No station selected until the user picks one.
        this.onRefresh = null;
        this.toolbarButtons = [
            {
                icon: "↻", // Reload stations from the server
                action: () => {
                    if (this.onRefresh) {
                        this.onRefresh();
                    }
                },
                height: 20
            }
        ];
    }

    /**
     * Replaces the station list, keeping the current selection when the same
     * station is still present.
     * @param {Array} stations - internetRadioStation entries from Subsonic.
     */
    setStations(stations) {
        const selectedId = this.pointer >= 0 ? this.songslist[this.pointer]?.id : null;

        this.songslist = stations
            .filter((station) => station && station.streamUrl)
            .map((station) => ({
                id: station.id,
                title: station.name || station.streamUrl,
                streamUrl: station.streamUrl,
                homePageUrl: station.homePageUrl || ""
            }));
        this.pointer = selectedId === null ? -1 : this.songslist.findIndex((station) => station.id === selectedId);
    }

    getMinPanelSize() {
        return { w: 190, h: 110 };
    }
}
