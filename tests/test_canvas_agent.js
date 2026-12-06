// @ts-ignore The test runner supplies Node built-ins and jsdom at runtime.
import assert from 'node:assert/strict';
// @ts-ignore Node declarations are not installed by the project.
import { readFileSync } from 'node:fs';
// @ts-ignore Node declarations are not installed by the project.
import test from 'node:test';
// @ts-ignore jsdom is available at runtime without declarations.
import { JSDOM } from 'jsdom';

const markup = readFileSync(new URL('../src/canvas_chat/static/index.html', import.meta.url), 'utf8');
const dom = new JSDOM(markup, { url: 'http://localhost/' });
Object.assign(globalThis, {
    window: dom.window,
    document: dom.window.document,
    Event: dom.window.Event,
    HTMLElement: dom.window.HTMLElement,
    HTMLButtonElement: dom.window.HTMLButtonElement,
    HTMLSelectElement: dom.window.HTMLSelectElement,
    HTMLTextAreaElement: dom.window.HTMLTextAreaElement,
    localStorage: dom.window.localStorage,
});

const { App } = await import('../src/canvas_chat/static/js/app.js');
const { AgentsFeature } = await import('../src/canvas_chat/static/js/plugins/agents.js');
const { createNode, NodeType, EdgeType } = await import('../src/canvas_chat/static/js/graph-types.js');
const { Actions, wrapNode } = await import('../src/canvas_chat/static/js/node-protocols.js');
const { StreamingManager } = await import('../src/canvas_chat/static/js/streaming-manager.js');
const { UndoManager } = await import('../src/canvas_chat/static/js/undo-manager.js');
const { escapeHtmlText } = await import('../src/canvas_chat/static/js/utils.js');

/** @typedef {import('../src/canvas_chat/static/js/graph-types.js').BaseNode & { status?: string, error?: string, canvasBranches?: {id: string, title: string}[] }} BoardNode */
/** @typedef {import('../src/canvas_chat/static/js/graph-types.js').Edge} Edge */
/** @typedef {{ mock: { method: (target: typeof globalThis, key: 'fetch', stub: (url: string, options: RequestInit) => Promise<Response>) => { mock: { calls: { arguments: [string, RequestInit] }[] } } }, test: (name: string, fn: (t: TestContext) => Promise<void>) => Promise<void> }} TestContext */

/** @type {(name: string, fn: (t: TestContext) => Promise<void>) => void} */
const runTest = test;

/** @param {string} sessionId */
function makeGraph(sessionId) {
    /** @type {Map<string, BoardNode>} */
    const nodes = new Map();
    /** @type {Edge[]} */
    const edges = [];
    return {
        sessionId,
        edges,
        ydoc: { transact: (/** @type {() => void} */ mutate) => mutate() },
        autoPosition: () => ({ x: 1000, y: 0 }),
        addNode: (/** @type {BoardNode} */ node) => nodes.set(node.id, node),
        addEdge: (/** @type {Edge} */ edge) => edges.push(edge),
        addNodesWithEdges(/** @type {BoardNode[]} */ children, /** @type {Edge[]} */ newEdges) {
            for (const node of children) this.addNode(node);
            for (const edge of newEdges) this.addEdge(edge);
        },
        getNode: (/** @type {string} */ id) => nodes.get(id),
        getAllNodes: () => [...nodes.values()],
        updateNode(/** @type {string} */ id, /** @type {Partial<BoardNode>} */ updates) {
            const node = nodes.get(id);
            return node && Object.assign(node, updates);
        },
        removeNode(/** @type {string} */ id) {
            nodes.delete(id);
            for (let index = edges.length - 1; index >= 0; index--) {
                if (edges[index].source === id || edges[index].target === id) edges.splice(index, 1);
            }
        },
    };
}

function fixture() {
    const graph = makeGraph('board');
    const feedback = createNode(NodeType.NOTE, 'Users requested export.', { title: 'Feedback' });
    const roadmap = createNode(NodeType.NOTE, 'Plan our first release.', { title: 'Roadmap' });
    graph.addNode(feedback);
    graph.addNode(roadmap);
    let selection = [feedback.id, roadmap.id];
    const canvas = {
        nodeElements: new Map(),
        getSelectedNodeIds: () => selection,
        clearSelection: () => { selection = []; },
        getNodeDimensions: () => new Map(),
        renderNode() {}, renderEdge() {}, removeNode() {}, removeEdge() {}, updateNodeContent() {},
    };
    const undoManager = new UndoManager();
    const streamingManager = new StreamingManager();
    const context = {
        graph, canvas, undoManager, streamingManager,
        chat: { getBaseUrlForModel: () => null, ensureCopilotAuthFresh: () => 'test-key' },
        storage: { getTemperature: () => null },
        saveSession() {}, updateEmptyState() {},
    };
    const agent = new AgentsFeature(/** @type {any} */ (context));
    return {
        agent, context, graph, feedback, roadmap, canvas, undoManager, streamingManager,
        runNode: () => graph.getAllNodes().find(({ type }) => type === NodeType.AGENT_RUN),
        replaceSelection: () => { selection = [feedback.id]; },
    };
}

const branchData = {
    branches: ['Export', 'Import', 'Search'].map((title) => ({ title, body: `Plan for ${title.toLowerCase()}.` })),
};
const branchEvent = `event: canvas_branches\ndata: ${JSON.stringify(branchData)}\n\n`;
const doneEvent = 'event: done\ndata: \n\n';

/**
 * @param {TestContext} t
 * @param {string} events
 * @param {() => void} [beforeStream]
 */
function stubAgentApi(t, events, beforeStream = () => {}) {
    return t.mock.method(globalThis, 'fetch', async (/** @type {string} */ url, /** @type {RequestInit} */ options) => {
        if (url.endsWith('/start')) {
            assert.equal(options.method, 'POST');
            return Response.json({ task_id: 'task' });
        }
        if (url.endsWith('/stop/task')) return Response.json({ cancelled: true });
        assert.match(url, /\/stream\/task$/);
        beforeStream();
        return new Response(events);
    });
}

runTest('composer submits the chosen parent and selection, then applies one undoable branch batch', async (t) => {
    const f = fixture();
    const fetchMock = stubAgentApi(t, branchEvent + branchEvent + doneEvent, f.replaceSelection);
    const app = Object.assign(Object.create(App.prototype), {
        canvas: f.canvas,
        graph: f.graph,
        undoManager: f.undoManager,
        saveSession() {},
        featureRegistry: { getFeature: () => f.agent },
        getCurrentModel: () => 'openai/test-model',
        chatInput: document.getElementById('chat-input'),
        selectedIndicator: document.getElementById('selected-nodes-indicator'),
        selectedCount: document.getElementById('selected-count'),
    });
    document.getElementById('canvas-agent-toggle')?.setAttribute('aria-pressed', 'true');
    app.updateSelectedIndicator(f.canvas.getSelectedNodeIds());
    const parent = /** @type {HTMLSelectElement} */ (document.getElementById('canvas-agent-parent'));
    assert.equal(parent.value, f.feedback.id);
    parent.value = f.roadmap.id;
    app.chatInput.value = 'Break the roadmap into three branches based on the feedback.';
    await app.handleSend();

    const request = JSON.parse(String(fetchMock.mock.calls[0].arguments[1].body));
    assert.equal(request.agent.model, 'openai/test-model');
    assert.deepEqual(request.canvas_context, {
        nodes: [f.feedback, f.roadmap].map(({ id, title, content }) => ({ id, title, content })),
        branch_parent_id: f.roadmap.id,
    });
    const run = f.runNode();
    if (!run) throw new Error('Expected a Canvas Agent run card.');
    assert.equal(run.status, 'completed');
    const branches = f.graph.edges.filter(({ type }) => type === EdgeType.BRANCH);
    assert.equal(branches.length, 3);
    assert.ok(branches.every(({ source }) => source === f.roadmap.id));
    assert.deepEqual(branches.map(({ target }) => f.graph.getNode(target)?.type), Array(3).fill(NodeType.NOTE));
    assert.deepEqual(run?.canvasBranches?.map(({ title }) => title), ['Export', 'Import', 'Search']);
    const card = document.createElement('div');
    card.innerHTML = wrapNode(run).renderContent(/** @type {any} */ ({ escapeHtml: escapeHtmlText }));
    assert.deepEqual([...card.querySelectorAll('.agent-run-branch-link')].map((link) => link.textContent), ['Export', 'Import', 'Search']);
    assert.equal(card.querySelector('.agent-run-undo-branches')?.textContent, 'Undo');
    const firstBranch = f.graph.getNode(branches[0].target);
    if (!firstBranch) throw new Error('Expected an editable branch.');
    const branchActions = wrapNode(firstBranch).getActions();
    assert.ok(branchActions.includes(Actions.EDIT_CONTENT));
    assert.ok(branchActions.includes(Actions.REPLY));
    assert.equal(f.undoManager.undoStack.length, 1);
    app.undo();
    assert.equal(f.graph.edges.filter(({ type }) => type === EdgeType.BRANCH).length, 0);
    assert.deepEqual(run?.canvasBranches, []);
    app.redo();
    assert.deepEqual(f.graph.edges.filter(({ type }) => type === EdgeType.BRANCH), branches);
});

runTest('a question creates an answer without creating branch nodes', async (t) => {
    const f = fixture();
    stubAgentApi(t, 'event: message\ndata: Prioritize export.\n\n' + doneEvent);
    await f.agent.runCanvasAgent('What should we prioritize?', 'openai/test-model', f.roadmap.id);
    assert.equal(f.runNode()?.content, 'Prioritize export.');
    assert.equal(f.graph.edges.some(({ type }) => type === EdgeType.BRANCH), false);
    assert.equal(f.undoManager.canUndo(), false);
});

runTest('invalid, interrupted, cancelled, and detached runs leave the branch batch unapplied', async (t) => {
    const scenarios = [
        { name: 'malformed batch', events: 'event: canvas_branches\ndata: {"branches":[{}]}\n\n' + doneEvent },
        { name: 'dropped stream', events: branchEvent },
        { name: 'missing parent', events: branchEvent + doneEvent,
            beforeStream: (/** @type {ReturnType<typeof fixture>} */ f) => f.graph.removeNode(f.roadmap.id) },
        { name: 'cancelled', events: branchEvent + doneEvent,
            beforeStream: (/** @type {ReturnType<typeof fixture>} */ f) => f.streamingManager.stop(f.runNode()?.id ?? '') },
        { name: 'switched canvas', events: branchEvent + doneEvent,
            beforeStream: (/** @type {ReturnType<typeof fixture>} */ f) => {
                f.agent.stopCanvasRuns();
                f.context.graph = makeGraph('other-board');
            } },
    ];
    for (const scenario of scenarios) {
        await t.test(scenario.name, async (subtest) => {
            const f = fixture();
            stubAgentApi(subtest, scenario.events, () => scenario.beforeStream?.(f));
            await f.agent.runCanvasAgent('Create branches.', 'openai/test-model', f.roadmap.id);
            assert.ok(['stopped', 'failed'].includes(f.runNode()?.status ?? ''));
            assert.equal(f.graph.edges.some(({ type }) => type === EdgeType.BRANCH), false);
            assert.equal(f.context.graph.edges.some(({ type }) => type === EdgeType.BRANCH), false);
            assert.equal(f.undoManager.canUndo(), false);
        });
    }
});
