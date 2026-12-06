// @ts-ignore Node declarations are not installed by the project.
import assert from 'node:assert/strict';
// @ts-ignore Node declarations are not installed by the project.
import test from 'node:test';
// @ts-ignore jsdom is available at runtime without declarations.
import { JSDOM } from 'jsdom';
import { buildSideChatMessages } from '../src/canvas_chat/static/js/side-chat.js';

const { window } = new JSDOM('', { url: 'http://localhost/' });
Object.assign(globalThis, { window, document: window.document });
const { App } = await import('../src/canvas_chat/static/js/app.js');

test('side chat preserves selected context with its original message', () => {
    const messages = buildSideChatMessages([
        {
            prompt: 'What does the image show?',
            sources: [
                { id: 'n1', label: 'Diagram', content: 'Architecture', imageData: 'YWJj', mimeType: 'image/png' },
            ],
            answer: 'Two services.',
            status: 'complete',
        },
        { prompt: 'Write a short poem.', sources: [], answer: '', status: 'pending' },
    ]);

    assert.equal(messages.length, 3);
    assert.equal(messages[0].role, 'user');
    const { content } = messages[0];
    if (!Array.isArray(content)) throw new Error('Expected a multimodal message.');
    assert.deepEqual(content[0], {
        type: 'image_url',
        image_url: { url: 'data:image/png;base64,YWJj' },
    });
    assert.match(content[1].text, /Diagram[\s\S]*What does the image show\?/);
    assert.deepEqual(messages[1], { role: 'assistant', content: 'Two services.' });
    assert.deepEqual(messages[2], { role: 'user', content: 'Write a short poem.' });
});

test('side chat streams text through the shared chat endpoint and handles interrupted streams', async () => {
    const app = Object.create(App.prototype);
    app.adminMode = true;
    app.buildLLMRequest = (/** @type {object} */ params) => ({ model: 'fixture/model', enable_tools: true, ...params });

    const messages = /** @type {import('../src/canvas_chat/static/js/chat.js').ChatMessage[]} */ ([
        { role: 'user', content: 'Hello' },
    ]);
    const controller = new AbortController();
    const originalFetch = globalThis.fetch;
    const chunk = 'event: message\ndata: First line\ndata: Second line\n\n';
    try {
        globalThis.fetch = async (url, options) => {
            assert.equal(url, '/api/chat');
            assert.equal(options?.signal, controller.signal);
            assert.deepEqual(JSON.parse(String(options?.body)), {
                model: 'fixture/model',
                enable_tools: false,
                messages,
            });
            return new Response(chunk + 'event: done\ndata: \n\n');
        };
        const chunks = /** @type {string[]} */ ([]);
        await app.streamSideChat(messages, controller.signal, (/** @type {string} */ text) => chunks.push(text));
        assert.deepEqual(chunks, ['First line\nSecond line']);

        globalThis.fetch = async () => new Response(chunk);
        await assert.rejects(
            app.streamSideChat(messages, controller.signal, () => {}),
            /closed before/
        );
    } finally {
        globalThis.fetch = originalFetch;
    }
});
