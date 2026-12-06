/**
 * Model browser modal for choosing the active chat model.
 */

import { storage } from './storage.js';
import { escapeHtmlText } from './utils.js';

/**
 * @typedef {Object} ModelInfo
 * @property {string} id
 * @property {string} name
 * @property {string} provider
 * @property {number} [context_window]
 * @property {boolean} [supports_reasoning]
 * @property {boolean} [supports_vision]
 * @property {number|null} [cost_tier] 0 (free/local) to 4 (flagship)
 * @property {number|null} [intelligence] 1-5
 * @property {number|null} [speed] 1-5
 */

/**
 * @param {number|undefined} tokens
 * @returns {string}
 */
export function formatContextWindow(tokens) {
    if (!tokens) return '128k';
    if (tokens >= 1000000) {
        const value = tokens / 1000000;
        return `${Number.isInteger(value) ? value : value.toFixed(1)}M`;
    }
    if (tokens >= 1000) {
        return `${Math.round(tokens / 1000)}k`;
    }
    return String(tokens);
}

const COST_LABELS = ['Free / local', 'Budget', 'Standard', 'Premium', 'Flagship'];
const MAX_COST_TIER = 4;
const MAX_RATING = 5;

/**
 * Render the cost tier as "$$$$" with unearned signs dimmed. Free/local models
 * get a text "Free" pill instead. Returns '' when the model is unrated.
 * @param {number|null|undefined} tier - 0 (free) to 4 (flagship)
 * @returns {string}
 */
export function renderCostBadge(tier) {
    if (tier === null || tier === undefined) return '';
    const clamped = Math.max(0, Math.min(MAX_COST_TIER, Math.round(tier)));
    const description = `Cost: ${COST_LABELS[clamped]} (relative estimate)`;
    const body =
        clamped === 0
            ? '<span class="model-stat-free">Free</span>'
            : '$'.repeat(MAX_COST_TIER)
                  .split('')
                  .map((sign, i) => `<span class="${i < clamped ? 'on' : 'off'}">${sign}</span>`)
                  .join('');
    return `<span class="model-stat model-stat-cost" title="${description}" aria-label="${description}" role="img">
        <span class="model-stat-label" aria-hidden="true">Cost</span>
        <span class="model-stat-value" aria-hidden="true">${body}</span>
    </span>`;
}

/**
 * Render a 1-5 rating as filled/hollow pips (shape, not just colour, carries
 * the value so it stays readable for colour-blind users).
 * @param {string} label - Visible label, e.g. "Smarts"
 * @param {string} description - Full name for tooltip / screen readers, e.g. "Intelligence"
 * @param {string} kind - CSS modifier
 * @param {number|null|undefined} value
 * @returns {string}
 */
export function renderPipBadge(label, description, kind, value) {
    if (value === null || value === undefined) return '';
    const clamped = Math.max(1, Math.min(MAX_RATING, Math.round(value)));
    const text = `${description}: ${clamped} of ${MAX_RATING} (relative estimate)`;
    const pips = Array.from({ length: MAX_RATING }, (_, i) => `<i class="${i < clamped ? 'on' : 'off'}"></i>`).join('');
    return `<span class="model-stat model-stat-${kind}" title="${text}" aria-label="${text}" role="img">
        <span class="model-stat-label" aria-hidden="true">${label}</span>
        <span class="model-stat-value model-pips" aria-hidden="true">${pips}</span>
    </span>`;
}

/**
 * Sort models by a rating. Unrated models always sink to the bottom; ties keep
 * their original (registry) order since Array#sort is stable.
 * @param {ModelInfo[]} models
 * @param {string} sortKey - 'default' | 'intelligence' | 'cost' | 'speed'
 * @returns {ModelInfo[]}
 */
export function sortModels(models, sortKey = 'default') {
    const keys = {
        intelligence: { field: 'intelligence', direction: -1 },
        speed: { field: 'speed', direction: -1 },
        cost: { field: 'cost_tier', direction: 1 },
    };
    const spec = keys[sortKey];
    if (!spec) return models;
    return [...models].sort((a, b) => {
        const av = a[spec.field];
        const bv = b[spec.field];
        const aMissing = av === null || av === undefined;
        const bMissing = bv === null || bv === undefined;
        if (aMissing || bMissing) return Number(aMissing) - Number(bMissing);
        return (av - bv) * spec.direction;
    });
}

/**
 * @param {ModelInfo[]} models
 * @returns {Array<{provider: string, count: number}>}
 */
export function getProviderCounts(models) {
    const counts = new Map();
    for (const model of models) {
        const provider = model.provider || model.id.split('/')[0] || 'Unknown';
        counts.set(provider, (counts.get(provider) || 0) + 1);
    }
    return Array.from(counts.entries())
        .map(([provider, count]) => ({ provider, count }))
        .sort((a, b) => a.provider.localeCompare(b.provider));
}

/**
 * @param {ModelInfo[]} models
 * @param {string} query
 * @param {string} provider
 * @returns {ModelInfo[]}
 */
export function filterModels(models, query = '', provider = 'all') {
    const normalizedQuery = query.trim().toLowerCase();
    return models.filter((model) => {
        const modelProvider = model.provider || model.id.split('/')[0] || 'Unknown';
        const matchesProvider = provider === 'all' || modelProvider === provider;
        if (!matchesProvider) return false;
        if (!normalizedQuery) return true;

        return [model.name, model.id, modelProvider].some((value) => String(value || '').toLowerCase().includes(normalizedQuery));
    });
}

/**
 * @param {ModelInfo[]} models
 * @param {string[]} recentIds
 * @returns {ModelInfo[]}
 */
export function getRecentAvailableModels(models, recentIds) {
    const byId = new Map(models.map((model) => [model.id, model]));
    return recentIds.map((id) => byId.get(id)).filter(Boolean);
}

/**
 *
 */
export class ModelBrowser {
    /**
     * @param {Object} app
     */
    constructor(app) {
        this.app = app;
        this.modal = document.getElementById('model-selector-modal');
        this.searchInput = /** @type {HTMLInputElement|null} */ (document.getElementById('model-selector-search'));
        this.providerFilters = document.getElementById('model-selector-provider-filters');
        this.recentSection = document.getElementById('model-selector-recent-section');
        this.recentList = document.getElementById('model-selector-recent-list');
        this.modelList = document.getElementById('model-selector-list');
        this.emptyState = document.getElementById('model-selector-empty');
        this.closeButton = document.getElementById('model-selector-close');
        this.sortSelect = /** @type {HTMLSelectElement|null} */ (document.getElementById('model-selector-sort'));
        this.selectedProvider = 'all';

        this.sortSelect?.addEventListener('change', () => this.render());
        this.closeButton?.addEventListener('click', () => this.close());
        this.searchInput?.addEventListener('input', () => this.render());
        this.providerFilters?.addEventListener('click', (event) => {
            const target = event.target;
            if (!(target instanceof Element)) return;
            const button = /** @type {HTMLElement|null} */ (target.closest('[data-provider-filter]'));
            if (!button) return;
            this.selectedProvider = button.dataset.providerFilter || 'all';
            this.render();
        });
        this.modelList?.addEventListener('click', (event) => this.handleModelClick(event));
        this.recentList?.addEventListener('click', (event) => this.handleModelClick(event));
    }

    /** @param {HTMLElement|null} [returnFocus] */
    open(returnFocus = null) {
        if (!this.modal) return;
        this.returnFocus = returnFocus;
        this.modal.style.display = 'flex';
        this.render();
        window.requestAnimationFrame(() => this.searchInput?.focus());
    }

    /**
     *
     */
    close() {
        if (this.modal) {
            this.modal.style.display = 'none';
            this.returnFocus?.focus();
            this.returnFocus = null;
        }
    }

    /**
     * @param {Event} event
     */
    handleModelClick(event) {
        const target = event.target;
        if (!(target instanceof Element)) return;
        const row = /** @type {HTMLElement|null} */ (target.closest('[data-model-id]'));
        if (!row) return;
        this.app.setCurrentModel(row.dataset.modelId || '', { addRecent: true });
        this.close();
    }

    /**
     *
     */
    render() {
        const models = this.app.availableModels || [];
        this.renderProviderFilters(models);
        this.renderRecentModels(models);
        this.renderModelList(models);
    }

    /**
     * @param {ModelInfo[]} models
     */
    renderProviderFilters(models) {
        if (!this.providerFilters) return;
        const providers = getProviderCounts(models);
        const allCount = models.length;
        const chips = [{ provider: 'all', label: 'All', count: allCount }]
            .concat(providers.map((item) => ({ ...item, label: item.provider })))
            .map((item) => {
                const isActive = item.provider === this.selectedProvider;
                return `<button class="model-provider-chip${isActive ? ' active' : ''}" type="button" data-provider-filter="${escapeHtmlText(item.provider)}">
                    <span>${escapeHtmlText(item.label)}</span>
                    <span class="model-provider-count">${item.count}</span>
                </button>`;
            })
            .join('');

        this.providerFilters.innerHTML = chips;
    }

    /**
     * @param {ModelInfo[]} models
     */
    renderRecentModels(models) {
        if (!this.recentSection || !this.recentList) return;
        const query = this.searchInput?.value || '';
        const recent = getRecentAvailableModels(models, storage.getRecentModels());
        const filteredRecent = filterModels(recent, query, this.selectedProvider);
        this.recentSection.style.display = filteredRecent.length > 0 ? 'block' : 'none';
        this.recentList.innerHTML = filteredRecent.map((model) => this.renderModelRow(model)).join('');
    }

    /**
     * @param {ModelInfo[]} models
     */
    renderModelList(models) {
        if (!this.modelList || !this.emptyState) return;
        const query = this.searchInput?.value || '';
        const filtered = sortModels(filterModels(models, query, this.selectedProvider), this.sortSelect?.value);
        this.modelList.innerHTML = filtered.map((model) => this.renderModelRow(model)).join('');

        if (models.length === 0) {
            this.emptyState.style.display = 'block';
            this.emptyState.textContent = 'No models are available. Configure API keys in Settings.';
        } else if (filtered.length === 0) {
            this.emptyState.style.display = 'block';
            this.emptyState.textContent = 'No models match the current filters.';
        } else {
            this.emptyState.style.display = 'none';
            this.emptyState.textContent = '';
        }
    }

    /**
     * @param {ModelInfo} model
     * @returns {string}
     */
    renderModelRow(model) {
        const currentModel = this.app.getCurrentModel();
        const isSelected = model.id === currentModel;
        const badges = [];
        if (model.supports_reasoning) badges.push('Reasoning');
        if (model.supports_vision) badges.push('Vision');

        return `<button class="model-selector-row${isSelected ? ' selected' : ''}" type="button" data-model-id="${escapeHtmlText(model.id)}">
            <span class="model-selector-main">
                <span class="model-selector-name">${escapeHtmlText(model.name || model.id)}</span>
                <span class="model-selector-id">${escapeHtmlText(model.id)}</span>
            </span>
            <span class="model-selector-stats">
                ${renderCostBadge(model.cost_tier)}
                ${renderPipBadge('Smarts', 'Intelligence', 'intelligence', model.intelligence)}
                ${renderPipBadge('Speed', 'Speed', 'speed', model.speed)}
            </span>
            <span class="model-selector-meta">
                <span>${escapeHtmlText(model.provider || 'Unknown')}</span>
                <span>${formatContextWindow(model.context_window)} ctx</span>
                ${badges.map((badge) => `<span>${badge}</span>`).join('')}
            </span>
        </button>`;
    }
}
