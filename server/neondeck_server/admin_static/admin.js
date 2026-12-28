"use strict";

const main = document.getElementById("main");
const message = document.getElementById("message");
const tabs = document.getElementById("tabs");
let csrf = null;
let currentTab = "library";
let pollTimer = null;
let drawing = 0; // Ignores answers for a view that was already replaced.

/** Builds an element. Text is always inserted as text, never as HTML. */
function el(name, options = {}, ...children) {
    const element = document.createElement(name);
    for (const [key, value] of Object.entries(options)) {
        if (key.startsWith("on")) {
            element.addEventListener(key.slice(2), value);
        } else if (key in element) {
            element[key] = value;
        } else {
            element.setAttribute(key, value);
        }
    }
    element.append(...children.filter((child) => child !== null));
    return element;
}

function say(text, bad = false) {
    message.textContent = text;
    message.classList.toggle("bad", bad);
}

async function api(method, path, body) {
    const options = { method, headers: {}, credentials: "same-origin" };
    if (method !== "GET") {
        options.headers["Content-Type"] = "application/json";
        options.headers["X-CSRF-Token"] = csrf || "";
        options.body = JSON.stringify(body || {});
    }
    let response;
    try {
        response = await fetch(`/admin/api/${path}`, options);
    } catch (error) {
        throw new Error("The server does not answer.");
    }
    const data = await response.json().catch(() => ({ error: `Error ${response.status}` }));
    if (response.status === 401 && path !== "login") {
        showLogin("The session ended. Sign in again.");
    }
    if (!response.ok) {
        throw new Error(data.error);
    }
    return data;
}

/** Runs a change, reports the result, and redraws the current tab. */
async function change(method, path, body, done) {
    main.inert = true; // A second click would act on data that is about to change.
    try {
        const result = await api(method, path, body);
        await show(currentTab);
        say(typeof done === "function" ? done(result) : done);
        return true;
    } catch (error) {
        if (csrf) {
            say(error.message, true);
        }
        return false;
    } finally {
        main.inert = false;
    }
}

function field(label, options) {
    return el("label", {}, label, el("input", options));
}

function check(label, name, checked, onchange) {
    return el("label", { className: "check" },
        el("input", { type: "checkbox", name, checked, ...(onchange ? { onchange } : {}) }), label);
}

/** A form whose submit handler receives its fields. */
function form(className, submit, ...children) {
    return el("form", {
        className,
        onsubmit: async (event) => {
            event.preventDefault();
            const button = event.target.querySelector("button.main");
            button.disabled = true;
            await submit(event.target.elements);
            button.disabled = false;
        }
    }, ...children);
}

function table(headings, rows, empty) {
    if (!rows.length) {
        return el("p", { className: "hint" }, empty);
    }
    return el("table", {},
        el("thead", {}, el("tr", {}, ...headings.map((text) => el("th", { scope: "col" }, text)))),
        el("tbody", {}, ...rows));
}

function newPassword(label) {
    return field(`${label} (10 characters or more)`, { type: "password", name: "password", required: true, minLength: 10, autocomplete: "new-password" });
}

// Sign in

function showLogin(text = "") {
    csrf = null;
    clearTimeout(pollTimer);
    drawing++;
    tabs.hidden = true;
    say(text, Boolean(text));
    main.replaceChildren(el("section", {}, el("h2", {}, "Sign in"),
        form("narrow", async (fields) => {
            try {
                csrf = (await api("POST", "login", { password: fields.password.value })).csrf;
                tabs.hidden = false;
                say("");
                await show("library");
            } catch (error) {
                say(error.message, true);
                fields.password.select();
            }
        },
        field("Admin password", { type: "password", name: "password", required: true, autocomplete: "current-password" }),
        el("button", { className: "main" }, "Sign in"))));
    main.querySelector("input").focus();
}

// Library

function scanSummary(status) {
    if (status.scanning) {
        return `Scanning: ${status.count.toLocaleString()} songs so far`;
    }
    const when = status.last_scan ? `Last scan: ${new Date(status.last_scan).toLocaleString()}` : "Never scanned";
    const last = status.last_result;
    return last ? `${when} (${last.added} added, ${last.updated} updated, ${last.missing} missing, ${last.seconds} s)` : when;
}

function libraryStatus(status) {
    const { totals, last_result: last } = status;
    const facts = [["Songs", totals.songs], ["Albums", totals.albums], ["Artists", totals.artists],
        ["Hours", Math.round(totals.duration / 3600)], ["Size", `${(totals.size / 1e9).toFixed(1)} GB`]];
    return [
        el("dl", {}, ...facts.map(([name, value]) =>
            el("div", {}, el("dt", {}, name), el("dd", {}, value.toLocaleString())))),
        el("p", {}, scanSummary(status)),
        last && last.problem_count ? el("details", {},
            el("summary", {}, `${last.problem_count} problems in the last scan`),
            el("ul", {}, ...last.problems.map((text) => el("li", {}, text)))) : null,
        el("div", { className: "row" },
            el("button", { type: "button", className: "main", disabled: status.scanning,
                onclick: () => change("POST", "scan", {}, "Scan started.") }, "Scan now"),
            totals.missing ? el("button", {
                type: "button", className: "danger", disabled: status.scanning,
                onclick: () => {
                    if (confirm(`Forget ${totals.missing} missing songs? They will also leave the playlists. No files are deleted.`)) {
                        change("POST", "purge", {}, (result) => `${result.songs} missing songs forgotten.`);
                    }
                }
            }, `Forget ${totals.missing} missing songs`) : null)
    ].filter(Boolean);
}

function folderTable(folders) {
    return table(["Name", "Path on the server", "Songs", "In use", ""], folders.map((folder) =>
        el("tr", { className: folder.enabled ? "" : "off" },
            el("td", {}, folder.name), el("td", { className: "path" }, folder.path),
            el("td", {}, folder.songs.toLocaleString()),
            el("td", {}, el("input", { type: "checkbox", checked: folder.enabled,
                "aria-label": `Use ${folder.name}`,
                onchange: (event) => change("PATCH", `folders/${folder.id}`,
                    { enabled: event.target.checked }, "Folder saved.").then((ok) => ok || show("library")) })),
            el("td", { className: "actions" },
                el("button", { type: "button", onclick: () => {
                    const name = prompt("Folder name", folder.name);
                    if (name) {
                        change("PATCH", `folders/${folder.id}`, { name }, "Folder saved.");
                    }
                } }, "Rename"),
                el("button", { type: "button", className: "danger", onclick: () => {
                    if (confirm(`Remove "${folder.name}" from the library? Its songs will leave the playlists. No files are deleted.`)) {
                        change("DELETE", `folders/${folder.id}`, {}, "Folder removed.");
                    }
                } }, "Remove")))), "No music folders yet.");
}

function fileSize(bytes) {
    return bytes < 1000 ? `${bytes} bytes` : bytes < 1e6 ? `${(bytes / 1000).toFixed(1)} KB` : `${(bytes / 1e6).toFixed(1)} MB`;
}

function reviewList({ total, songs }) {
    const list = table(["File on the server", "Size", "Reason"], songs.map((song) => el("tr", {},
        el("td", { className: "path" }, song.path),
        el("td", { className: "size" }, fileSize(song.size)), el("td", {}, song.reason))),
    "No damaged files found.");
    return total ? [
        el("p", {}, `${total.toLocaleString()} songs could not be read and probably do not play. ` +
            "Replace or delete the files yourself, then scan again. Nothing is deleted from here."),
        list,
        total > songs.length ? el("p", { className: "hint" }, `Showing the first ${songs.length}.`) : ""
    ] : [list];
}

async function libraryTab(view) {
    const [status, { folders }, review] = await Promise.all(
        [api("GET", "status"), api("GET", "folders"), api("GET", "review")]);
    const files = el("div", {}, ...reviewList(review));
    const live = el("div", {}, ...libraryStatus(status));
    const folderList = el("div", {}, folderTable(folders));
    const interval = [[0, "Only when the server starts"], [1, "Every hour"], [6, "Every 6 hours"],
        [24, "Every day"], [168, "Every week"]];
    if (!interval.some(([hours]) => hours === status.scan_interval_hours)) {
        interval.push([status.scan_interval_hours, `Every ${status.scan_interval_hours} hours`]);
    }

    let scanning = status.scanning;
    const poll = async () => {
        try {
            const next = await api("GET", "status");
            if (view !== drawing) {
                return;
            }
            if (scanning && !next.scanning) {
                const [{ folders: updated }, found] = await Promise.all(
                    [api("GET", "folders"), api("GET", "review")]);
                if (view !== drawing) {
                    return;
                }
                folderList.replaceChildren(folderTable(updated));
                files.replaceChildren(...reviewList(found));
            }
            // Redrawing while idle would close the open list of problems.
            if (scanning || next.scanning) {
                live.replaceChildren(...libraryStatus(next));
            }
            scanning = next.scanning;
        } catch (error) {
            // Keeps trying: the server may be restarting.
        }
        if (view === drawing) {
            pollTimer = setTimeout(poll, 2000);
        }
    };
    pollTimer = setTimeout(poll, 1000);

    return [
        el("section", {}, el("h2", {}, "Status"), live,
            el("div", { className: "row" }, el("label", {}, "Automatic scan",
                el("select", { onchange: (event) => change("PATCH", "settings",
                    { scan_interval_hours: Number(event.target.value) }, "Schedule saved.") },
                ...interval.map(([hours, text]) => el("option", {
                    value: String(hours), selected: hours === status.scan_interval_hours }, text)))))),
        el("section", {}, el("h2", {}, "Music folders"),
            folderList,
            form("", (fields) => change("POST", "folders",
                { path: fields.path.value, name: fields.name.value }, "Folder added. Scanning it now."),
            field("Full path on the server", { name: "path", required: true, placeholder: "D:\\Music or /srv/music" }),
            field("Name (optional)", { name: "name" }),
            el("button", { className: "main" }, "Add folder"))),
        el("section", {}, el("h2", {}, "Files to review"), files)
    ];
}

// Users

async function usersTab() {
    const [{ users }, { folders }] = await Promise.all([api("GET", "users"), api("GET", "folders")]);
    return [el("section", {}, el("h2", {}, "Users"),
        table(["Name", "Can sign in", "Music folders", ""], users.map((user) => {
            const save = (body, done) => change("PATCH", `users/${user.id}`, body, done)
                .then((ok) => ok || show("users"));
            return el("tr", { className: user.enabled ? "" : "off" },
                el("td", {}, user.name, user.short_password
                    ? el("p", { className: "bad" }, "Short password: change it") : ""),
                el("td", {}, el("input", { type: "checkbox", checked: user.enabled,
                    "aria-label": `${user.name} can sign in`,
                    onchange: (event) => save({ enabled: event.target.checked }, "User saved.") })),
                el("td", {},
                    check("All", "all", user.all_folders, (event) => save(
                        { all_folders: event.target.checked }, "Access saved.")),
                    ...(user.all_folders ? [] : folders.map((folder) => check(folder.name, "folder",
                        user.folders.includes(folder.id), (event) => save({
                            folders: event.target.checked ? [...user.folders, folder.id]
                                : user.folders.filter((id) => id !== folder.id)
                        }, "Access saved."))))),
                el("td", { className: "actions" },
                    el("button", { type: "button", onclick: (event) => {
                        const row = event.target.closest("tr");
                        if (row.nextSibling?.classList?.contains("editor")) {
                            row.nextSibling.remove();
                            return;
                        }
                        row.after(el("tr", { className: "editor" }, el("td", { colSpan: 4 },
                            form("", (fields) => change("PATCH", `users/${user.id}`,
                                { password: fields.password.value }, `Password changed for ${user.name}.`),
                            newPassword(`New password for ${user.name}`),
                            el("button", { className: "main" }, "Save password")))));
                        row.nextSibling.querySelector("input").focus();
                    } }, "Password"),
                    el("button", { type: "button", className: "danger", onclick: () => {
                        if (confirm(`Delete ${user.name} and their ${user.playlists} playlists?`)) {
                            change("DELETE", `users/${user.id}`, {}, "User deleted.");
                        }
                    } }, "Delete")));
        }), "No users yet."),
        form("", (fields) => change("POST", "users",
            { name: fields.name.value, password: fields.password.value }, "User added."),
        field("Name", { name: "name", required: true, autocomplete: "off" }), newPassword("Password"),
        el("button", { className: "main" }, "Add user")),
        el("p", { className: "hint" }, "The Subsonic protocol requires the server to store these passwords in a recoverable form. Use passwords that are not used anywhere else."))];
}

// Radio

function radioForm(radio, submit, button) {
    return form("", (fields) => submit({
        name: fields.name.value, stream_url: fields.url.value,
        homepage_url: fields.homepage.value, relayed: fields.relayed.checked
    }),
    field("Name", { name: "name", required: true, value: radio.name || "" }),
    el("label", {}, "Audio stream address", el("input", {
        name: "url", type: "url", required: true, value: radio.stream_url || "",
        oninput: (event) => {
            if (!radio.id) { // Browsers block HTTP audio on an HTTPS page.
                event.target.form.elements.relayed.checked = /^http:/i.test(event.target.value);
            }
        }
    })),
    field("Home page (optional)", { name: "homepage", type: "url", value: radio.homepage_url || "" }),
    check("Relay through this server", "relayed", Boolean(radio.relayed)),
    el("button", { className: "main" }, button));
}

async function radioTab() {
    const { radios } = await api("GET", "radios");
    return [el("section", {}, el("h2", {}, "Radio stations"),
        table(["Name", "Stream", "Playback", ""], radios.map((radio) => el("tr", {},
            el("td", {}, radio.name), el("td", { className: "path" }, radio.stream_url),
            el("td", {}, radio.relayed ? "Relayed" : "Direct"),
            el("td", { className: "actions" },
                el("button", { type: "button", onclick: (event) => {
                    const row = event.target.closest("tr");
                    if (row.nextSibling?.classList?.contains("editor")) {
                        row.nextSibling.remove();
                        return;
                    }
                    row.after(el("tr", { className: "editor" }, el("td", { colSpan: 4 },
                        radioForm(radio, (body) => change("PATCH", `radios/${radio.id}`, body, "Station saved."), "Save"))));
                    row.nextSibling.querySelector("input").focus();
                } }, "Edit"),
                el("button", { type: "button", className: "danger", onclick: () => {
                    if (confirm(`Delete ${radio.name}?`)) {
                        change("DELETE", `radios/${radio.id}`, {}, "Station deleted.");
                    }
                } }, "Delete")))), "No stations yet."),
        radioForm({}, (body) => change("POST", "radios", body, "Station added."), "Add station"),
        el("p", { className: "hint" }, "Relayed stations work over HTTPS with effects and visualizers, and use this server's bandwidth for each listener. Direct stations connect the player to the station itself. Reload the station list in the player after a change."))];
}

// Server

function conversionInfo({ program, problem, missing }) {
    if (!program) {
        return [el("p", { className: "bad" }, `Not available: ${problem}.`),
            el("p", { className: "hint" }, "Browsers cannot play WMA, APE, and some other formats without it. Install ffmpeg and restart the server.")];
    }
    return [el("p", { className: "good" }, "Formats that browsers cannot play are converted to MP3."),
        el("p", { className: "hint" }, program),
        missing.length ? el("p", { className: "hint" }, `This ffmpeg cannot read: ${missing.join(", ")}.`) : null
    ].filter(Boolean);
}

async function serverTab(view) {
    const certificate = el("div", {}, el("p", { className: "hint" }, "Checking the public address…"));
    api("GET", "certificate").then((info) => {
        if (view !== drawing) {
            return;
        }
        if (!info.url) {
            certificate.replaceChildren(el("p", {}, "No public address. Set public_url in the configuration file to use the server from other devices over HTTPS."));
            return;
        }
        const lines = [el("p", {}, info.url)];
        if (info.error) {
            lines.push(el("p", { className: "bad" }, info.error));
        } else {
            const days = Math.floor((new Date(info.expires) - Date.now()) / 86400000);
            lines.push(
                el("p", { className: days <= 30 ? "bad" : "good" },
                    `Certificate valid until ${new Date(info.expires).toLocaleDateString()} (${days} days)${days <= 30 ? ". Renew it soon." : ""}`),
                el("p", { className: "hint" }, `Issued by ${info.issuer} for ${info.domains.join(", ")}`));
        }
        certificate.replaceChildren(...lines);
    }).catch((error) => certificate.replaceChildren(el("p", { className: "bad" }, error.message)));
    const status = await api("GET", "status");

    return [
        el("section", {}, el("h2", {}, "HTTPS"), certificate),
        el("section", {}, el("h2", {}, "Audio conversion"), ...conversionInfo(status.conversion)),
        el("section", {}, el("h2", {}, "Admin password"),
            form("narrow", async (fields) => {
                if (fields.password.value !== fields.repeat.value) {
                    say("The new passwords do not match.", true);
                    return;
                }
                try {
                    await api("POST", "password", { current: fields.current.value, password: fields.password.value });
                    showLogin();
                    say("Password changed. Sign in with the new one.");
                } catch (error) {
                    say(error.message, true);
                }
            },
            field("Current password", { type: "password", name: "current", required: true, autocomplete: "current-password" }),
            field("New password (10 characters or more)", { type: "password", name: "password", required: true, minLength: 10, autocomplete: "new-password" }),
            field("Repeat new password", { type: "password", name: "repeat", required: true, autocomplete: "new-password" }),
            el("button", { className: "main" }, "Change password"))),
        el("p", { className: "hint" }, `Neon Deck Server ${status.version}`)
    ];
}

const views = { library: libraryTab, users: usersTab, radio: radioTab, server: serverTab };

async function show(name) {
    clearTimeout(pollTimer);
    const view = ++drawing;
    currentTab = name;
    for (const button of tabs.querySelectorAll("[data-tab]")) {
        if (button.dataset.tab === name) {
            button.setAttribute("aria-current", "page");
        } else {
            button.removeAttribute("aria-current");
        }
    }
    try {
        const content = await views[name](view);
        if (view === drawing) {
            main.replaceChildren(...content);
        }
    } catch (error) {
        if (view === drawing) {
            say(error.message, true);
        }
    }
}

for (const button of tabs.querySelectorAll("[data-tab]")) {
    button.addEventListener("click", () => {
        say("");
        show(button.dataset.tab);
    });
}
document.getElementById("logout").addEventListener("click", async () => {
    await api("POST", "logout").catch(() => {});
    showLogin();
});

api("GET", "session").then((session) => {
    if (!session.configured) {
        main.replaceChildren(el("section", {}, el("h2", {}, "Set the admin password"),
            el("p", {}, "Run this command on the server, then reload the page:"),
            el("pre", {}, "neondeck-server admin set-password")));
    } else if (session.csrf) {
        csrf = session.csrf;
        tabs.hidden = false;
        show("library");
    } else {
        showLogin();
    }
}).catch((error) => say(error.message, true));
