const assert = require("node:assert/strict");
const { readFileSync } = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const script = readFileSync(path.join(__dirname, "../static/script.js"), "utf8");
const storageKey = "travora_conversation_v1";
const firstThread = "trip_" + "a".repeat(32);
const nextThread = "trip_" + "b".repeat(32);
const firstRevision = "c".repeat(32);
const nextRevision = "d".repeat(32);

function createBrowser(storage = new Map(), globals = {}) {
    function createElement() {
        const classes = new Set();
        const listeners = new Map();
        return {
            disabled: false,
            style: {},
            value: "",
            classList: {
                add: (name) => classes.add(name),
                remove: (name) => classes.delete(name),
                contains: (name) => classes.has(name),
                toggle: (name, enabled) => enabled ? classes.add(name) : classes.delete(name)
            },
            replaceChildren() {},
            append() {},
            appendChild() {},
            addEventListener: (event, listener) => listeners.set(event, listener),
            dispatch: (event) => listeners.get(event)({ type: event }),
            scrollIntoView() {},
            focus() {}
        };
    }

    const elements = new Map();
    function element(id) {
        if (!elements.has(id)) {
            elements.set(id, createElement());
        }
        return elements.get(id);
    }

    const requests = [];
    const responses = [];
    const window = createElement();
    const context = vm.createContext({
        window,
        document: { getElementById: element, createElement },
        sessionStorage: {
            getItem: (key) => storage.get(key),
            setItem: (key, value) => storage.set(key, value)
        },
        fetch: async (url, options) => {
            assert.equal(url, "/api/travel");
            requests.push(JSON.parse(options.body));
            const response = responses.shift();
            assert.ok(response, "Unexpected request");
            return response;
        },
        ...globals
    });
    vm.runInContext(script, context);

    return {
        element,
        requests,
        window,
        run: (expression) => vm.runInContext(expression, context),
        respond(body) {
            responses.push({ ok: true, json: async () => ({ success: true, ...body }) });
        },
        snapshot: () => JSON.parse(storage.get(storageKey))
    };
}

test("composer measures wrapped text again on input and viewport resize", () => {
    const browser = createBrowser();
    const input = browser.element("userInput");
    input.value = "A long travel request";
    input.selectionEnd = input.value.length;
    input.scrollHeight = 120;
    input.dispatch("input");
    assert.equal(input.style.blockSize, "120px");
    assert.equal(input.scrollTop, 120);

    input.scrollTop = 24;
    input.scrollHeight = 168;
    browser.window.dispatch("resize");
    assert.equal(input.style.blockSize, "168px");
    assert.equal(input.scrollTop, 24);

    input.selectionEnd = 4;
    input.dispatch("input");
    assert.equal(input.scrollTop, 24);

    input.value = "";
    input.dispatch("input");
    assert.equal(input.style.blockSize, "");
});

test("successful send restores the compact composer", async () => {
    const browser = createBrowser();
    const input = browser.element("userInput");
    input.value = "Plan a trip to London.\nI can travel in May.";
    input.scrollHeight = 92;
    input.dispatch("input");
    assert.equal(input.style.blockSize, "92px");

    browser.respond({
        status: "requires_input", response_type: "clarification", thread_id: firstThread,
        answer: "How many travellers?"
    });
    await browser.run("sendMessage()");

    assert.equal(input.value, "");
    assert.equal(input.style.blockSize, "");
    assert.equal(input.disabled, false);
});

for (const { label, message, answer, travelMessage } of [
    {
        label: "scope reply",
        message: "Who invented Python?",
        answer: "I can help with travel planning.",
        travelMessage: "Plan a trip to Rome."
    },
    {
        label: "greeting",
        message: "Hi",
        answer: "Hi! I can help you plan a trip. Where would you like to go?",
        travelMessage: "Hi, plan a trip to London."
    }
]) {
    test(`${label} preserves history across refresh and permits a fresh START`, async () => {
        const storage = new Map();
        const browser = createBrowser(storage);
        browser.respond({
            status: "completed", response_type: "message", thread_id: firstThread,
            answer
        });
        browser.element("userInput").value = message;
        await browser.run("sendMessage()");

        const snapshot = browser.snapshot();
        assert.equal(snapshot.threadId, null);
        assert.equal(snapshot.messages[1].content, answer);
        assert.equal(browser.element("userInput").disabled, false);
        assert.equal(browser.element("resultSection").classList.contains("hidden"), true);
        assert.equal(browser.element("copyBtn").disabled, true);
        assert.equal(browser.element("downloadBtn").disabled, true);

        const refreshed = createBrowser(storage);
        refreshed.respond({
            status: "requires_input", response_type: "clarification", thread_id: nextThread,
            answer: "When would you like to travel?"
        });
        refreshed.element("userInput").value = travelMessage;
        await refreshed.run("sendMessage()");

        assert.deepEqual(refreshed.requests, [{ action: "start", message: travelMessage }]);
        assert.deepEqual(refreshed.snapshot().messages.slice(0, 2), snapshot.messages);
        assert.equal(refreshed.snapshot().threadId, nextThread);
        assert.equal(refreshed.snapshot().status, "requires_input");
    });
}

test("BUILD displays and enables export for an itinerary-only travel result", async () => {
    const storage = new Map([[storageKey, JSON.stringify({
        status: "requires_confirmation", threadId: firstThread, messages: [],
        briefRevision: firstRevision,
        brief: { destination: "Rome" }
    })]]);
    const browser = createBrowser(storage);
    assert.equal(browser.element("buildPlanBtn").disabled, false);
    assert.equal(browser.element("tripBriefSection").classList.contains("hidden"), false);

    browser.respond({
        status: "completed", response_type: "travel_result", thread_id: firstThread,
        answer: "Three days in Rome", flight_results: "", hotel_results: "",
        activity_results: ""
    });
    await browser.run("buildPlan()");

    assert.deepEqual(browser.requests, [
        { action: "build", thread_id: firstThread, brief_revision: firstRevision }
    ]);
    assert.equal(browser.element("resultSection").classList.contains("hidden"), false);
    assert.equal(browser.element("resultBox").textContent, "Three days in Rome");
    assert.equal(browser.element("copyBtn").disabled, false);
    assert.equal(browser.element("downloadBtn").disabled, false);
    assert.equal(browser.element("userInput").disabled, true);
});

test("a technical clarification hides the old brief and requires a new BUILD", async () => {
    const storage = new Map([[storageKey, JSON.stringify({
        status: "requires_confirmation", responseType: "trip_brief",
        threadId: firstThread, messages: [],
        briefRevision: firstRevision,
        brief: { origin: "Unknown departure", destination: "Rome" }
    })]]);
    const browser = createBrowser(storage);
    browser.respond({
        status: "requires_input", response_type: "clarification", thread_id: firstThread,
        answer: "What city, country, or airport will you be departing from?"
    });
    await browser.run("buildPlan()");

    assert.equal(browser.snapshot().brief, null);
    assert.equal(browser.snapshot().briefRevision, null);
    assert.equal(browser.element("tripBriefSection").classList.contains("hidden"), true);
    assert.equal(browser.element("buildPlanBtn").disabled, true);
    assert.equal(browser.element("userInput").disabled, false);

    const refreshed = createBrowser(storage);
    refreshed.respond({
        status: "requires_confirmation", response_type: "trip_brief", thread_id: firstThread,
        brief_revision: nextRevision,
        brief: { origin: "Athens", destination: "Rome" },
        answer: "Please review your trip details."
    });
    refreshed.element("userInput").value = "Athens";
    await refreshed.run("sendMessage()");

    assert.deepEqual(refreshed.requests, [
        { action: "reply", thread_id: firstThread, message: "Athens" }
    ]);
    assert.equal(refreshed.snapshot().brief.origin, "Athens");
    assert.equal(refreshed.snapshot().briefRevision, nextRevision);
    assert.equal(refreshed.element("buildPlanBtn").disabled, false);
    assert.equal(refreshed.element("tripBriefSection").classList.contains("hidden"), false);
    assert.equal(refreshed.element("resultSection").classList.contains("hidden"), true);
    assert.equal(refreshed.element("downloadBtn").disabled, true);
});

test("wrong-thread resume keeps the pending session blocked, including after refresh", async () => {
    const storage = new Map([[storageKey, JSON.stringify({
        status: "requires_confirmation", responseType: "trip_brief",
        threadId: firstThread, messages: [], brief: { destination: "Rome" }
    })]]);
    const browser = createBrowser(storage);
    browser.respond({
        status: "requires_confirmation", response_type: "trip_brief", thread_id: nextThread,
        brief_revision: nextRevision,
        brief: { destination: "Paris" }, answer: "Review this trip."
    });
    browser.element("userInput").value = "Change the destination to Paris.";
    await browser.run("sendMessage()");

    assert.equal(browser.snapshot().threadId, firstThread);
    assert.equal(browser.snapshot().brief.destination, "Rome");
    assert.equal(browser.snapshot().blocked, true);
    assert.match(browser.element("errorBox").textContent, /Unexpected session change/);
    assert.equal(browser.element("buildPlanBtn").disabled, true);

    const refreshed = createBrowser(storage);
    assert.equal(refreshed.element("buildPlanBtn").disabled, true);
    await refreshed.run("buildPlan()");
    assert.deepEqual(refreshed.requests, []);
});

test("a saved brief without a revision must be reviewed again before BUILD", async () => {
    const storage = new Map([[storageKey, JSON.stringify({
        status: "requires_confirmation", responseType: "trip_brief",
        threadId: firstThread, messages: [], brief: { destination: "Rome" }
    })]]);
    const browser = createBrowser(storage);
    assert.equal(browser.element("editBriefBtn").disabled, false);
    assert.equal(browser.element("buildPlanBtn").disabled, true);
    await browser.run("buildPlan()");
    assert.deepEqual(browser.requests, []);

    browser.respond({
        status: "requires_confirmation", response_type: "trip_brief", thread_id: firstThread,
        brief_revision: nextRevision, brief: { destination: "Rome" },
        answer: "Your trip brief is unchanged."
    });
    browser.element("userInput").value = "Keep Rome.";
    await browser.run("sendMessage()");
    const refreshed = createBrowser(storage);
    assert.equal(refreshed.element("buildPlanBtn").disabled, false);
    refreshed.respond({
        status: "completed", response_type: "travel_result",
        thread_id: firstThread, answer: "A Rome itinerary."
    });
    await refreshed.run("buildPlan()");
    assert.deepEqual(refreshed.requests, [
        { action: "build", thread_id: firstThread, brief_revision: nextRevision }
    ]);
});

test("CANCEL still clears the active session after a typed cancellation", async () => {
    const storage = new Map([[storageKey, JSON.stringify({
        status: "requires_input", responseType: "clarification",
        threadId: firstThread, messages: []
    })]]);
    const browser = createBrowser(storage);
    browser.respond({
        status: "cancelled", response_type: "message", thread_id: firstThread,
        answer: "Trip planning cancelled."
    });

    await browser.run("newTrip()");

    assert.deepEqual(browser.requests, [{ action: "cancel", thread_id: firstThread }]);
    assert.equal(browser.snapshot().threadId, null);
    assert.equal(browser.snapshot().status, "idle");
    assert.equal(browser.element("userInput").disabled, false);
});

test("legacy completed snapshots keep chat history with export disabled", () => {
    const messages = [{ role: "user", content: "Plan a trip to Rome." }];
    const storage = new Map([[storageKey, JSON.stringify({
        status: "completed", threadId: firstThread, messages, answer: "Ambiguous old answer"
    })]]);
    const browser = createBrowser(storage);

    assert.deepEqual(JSON.parse(browser.run("JSON.stringify(state.messages)")), messages);
    assert.equal(browser.run("state.threadId"), null);
    assert.equal(browser.element("userInput").disabled, false);
    assert.equal(browser.element("resultSection").classList.contains("hidden"), true);
    assert.equal(browser.element("copyBtn").disabled, true);
    assert.equal(browser.element("downloadBtn").disabled, true);
});

test("PDF export uses only the travel result and lets tables span pages", async () => {
    const exports = [];
    const globals = {
        html2pdf() {
            const exportRequest = {};
            return {
                set(options) {
                    exportRequest.pagebreak = options.pagebreak;
                    return this;
                },
                from(element) {
                    exportRequest.source = element;
                    return this;
                },
                async save() {
                    exports.push(exportRequest);
                }
            };
        }
    };
    const chat = createBrowser(new Map(), globals);
    await chat.run("downloadPDF()");
    assert.equal(exports.length, 0);

    const storage = new Map([[storageKey, JSON.stringify({
        status: "completed", responseType: "travel_result",
        threadId: firstThread, messages: [], answer: "Three days in Rome"
    })]]);
    const browser = createBrowser(storage, globals);
    await browser.run("downloadPDF()");

    assert.equal(exports.length, 1);
    assert.equal(exports[0].source, browser.element("pdfContent"));
    const { avoid, mode } = exports[0].pagebreak;
    assert.ok(avoid.includes("thead"));
    assert.ok(avoid.includes("tr"));
    assert.ok(!avoid.includes("table"));
    assert.ok(!mode.includes("avoid-all"));
});
