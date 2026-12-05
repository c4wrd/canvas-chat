import { assertEqual } from './test_helpers/assertions.js';

global.localStorage = {
    getItem: () => null,
    setItem: () => {},
    removeItem: () => {},
    clear: () => {},
};

const { filterModels, formatContextWindow, getProviderCounts, getRecentAvailableModels, renderCostBadge, renderPipBadge, sortModels } =
    await import(
        '../src/canvas_chat/static/js/model-browser.js'
    );

let passed = 0;
let failed = 0;

function test(name, fn) {
    try {
        fn();
        console.log(`✓ ${name}`);
        passed++;
    } catch (err) {
        console.log(`✗ ${name}`);
        console.log(`  Error: ${err.message}`);
        failed++;
    }
}

const models = [
    {
        id: 'openai/gpt-4o-mini',
        name: 'GPT-4o Mini',
        provider: 'OpenAI',
        context_window: 128000,
    },
    {
        id: 'anthropic/claude-sonnet-4-20250514',
        name: 'Claude Sonnet 4',
        provider: 'Anthropic',
        context_window: 200000,
    },
    {
        id: 'openai/o3',
        name: 'o3',
        provider: 'OpenAI',
        context_window: 200000,
    },
];

test('filterModels matches model name case-insensitively', () => {
    const result = filterModels(models, 'sonnet', 'all');
    assertEqual(
        result.map((model) => model.id),
        ['anthropic/claude-sonnet-4-20250514']
    );
});

test('filterModels matches provider and query together', () => {
    const result = filterModels(models, 'gpt', 'OpenAI');
    assertEqual(
        result.map((model) => model.id),
        ['openai/gpt-4o-mini']
    );
});

test('getProviderCounts returns sorted provider counts', () => {
    assertEqual(getProviderCounts(models), [
        { provider: 'Anthropic', count: 1 },
        { provider: 'OpenAI', count: 2 },
    ]);
});

test('getRecentAvailableModels preserves recent order and skips unavailable models', () => {
    const result = getRecentAvailableModels(models, ['openai/o3', 'missing/model', 'openai/gpt-4o-mini']);
    assertEqual(
        result.map((model) => model.id),
        ['openai/o3', 'openai/gpt-4o-mini']
    );
});

test('formatContextWindow formats common context sizes', () => {
    assertEqual(formatContextWindow(128000), '128k');
    assertEqual(formatContextWindow(1048576), '1.0M');
    assertEqual(formatContextWindow(undefined), '128k');
});

const rated = [
    { id: 'a', name: 'A', cost_tier: 3, intelligence: 4, speed: 2 },
    { id: 'b', name: 'B' },
    { id: 'c', name: 'C', cost_tier: 1, intelligence: 4, speed: 5 },
    { id: 'd', name: 'D', cost_tier: 0, intelligence: 2, speed: 3 },
];

test('sortModels by cost puts cheapest first and unrated last', () => {
    assertEqual(sortModels(rated, 'cost').map((m) => m.id), ['d', 'c', 'a', 'b']);
});

test('sortModels by intelligence is highest first, stable on ties, unrated last', () => {
    assertEqual(sortModels(rated, 'intelligence').map((m) => m.id), ['a', 'c', 'd', 'b']);
});

test('sortModels default keeps original order and does not mutate', () => {
    assertEqual(sortModels(rated, 'default').map((m) => m.id), ['a', 'b', 'c', 'd']);
    assertEqual(rated.map((m) => m.id), ['a', 'b', 'c', 'd']);
});

test('renderCostBadge shows lit and dim dollar signs with an accessible label', () => {
    const html = renderCostBadge(2);
    assertEqual(html.match(/class="on"/g).length, 2);
    assertEqual(html.match(/class="off"/g).length, 2);
    assertEqual(html.includes('aria-label="Cost: Standard'), true);
});

test('renderCostBadge shows Free for local models and nothing when unrated', () => {
    assertEqual(renderCostBadge(0).includes('Free'), true);
    assertEqual(renderCostBadge(undefined), '');
    assertEqual(renderCostBadge(null), '');
});

test('renderPipBadge fills the right number of pips and clamps out-of-range values', () => {
    assertEqual(renderPipBadge('Smarts', 'Intelligence', 'intelligence', 4).match(/<i class="on">/g).length, 4);
    assertEqual(renderPipBadge('Smarts', 'Intelligence', 'intelligence', 99).match(/<i class="on">/g).length, 5);
    assertEqual(renderPipBadge('Speed', 'Speed', 'speed', undefined), '');
});

console.log(`\n${passed} passed, ${failed} failed`);
process.exit(failed > 0 ? 1 : 0);
