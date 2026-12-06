/**
 * Storage module - IndexedDB for sessions, localStorage for settings
 */

// =============================================================================
// Type Definitions (JSDoc)
// =============================================================================

/**
 * Session stored in IndexedDB
 * @typedef {Object} Session
 * @property {string} id - Session UUID
 * @property {string} name - Session display name
 * @property {import('./graph-types.js').Node[]} nodes - Array of nodes
 * @property {import('./graph-types.js').Edge[]} edges - Array of edges
 * @property {Object.<string, {name: string, color: string}>} [tags] - Tag definitions
 * @property {number} created_at - Creation timestamp (Unix ms)
 * @property {number} updated_at - Last update timestamp (Unix ms)
 * @property {number} [imported_at] - Import timestamp (if imported)
 * @property {number|null} [deleted_at] - Trash timestamp, or null when restored
 */

/**
 * Exported session file format (.canvaschat)
 * @typedef {Session & {
 *   version: number,
 *   exported_at: string
 * }} ExportedSession
 */

/**
 * API keys stored in localStorage
 * @typedef {Object} ApiKeys
 * @property {string} [openai] - OpenAI API key
 * @property {string} [anthropic] - Anthropic API key
 * @property {string} [google] - Google (Gemini) API key
 * @property {string} [groq] - Groq API key
 * @property {string} [github] - GitHub Models API key
 * @property {string} [openrouter] - OpenRouter API key
 * @property {string} [exa] - Exa search API key
 * @property {string} [perplexity] - Perplexity API key
 */

/**
 * GitHub Copilot auth data stored in localStorage
 * @typedef {Object} CopilotAuth
 * @property {string} accessToken - GitHub OAuth access token
 * @property {string} apiKey - Copilot API key
 * @property {number} expiresAt - Unix timestamp (seconds)
 */

/**
 * Custom model configuration
 * @typedef {Object} CustomModel
 * @property {string} id - LiteLLM-compatible model ID (e.g., "openai/gpt-4.1-mini")
 * @property {string} name - Display name
 * @property {string} provider - Always "Custom" for custom models
 * @property {number} context_window - Context window size in tokens
 * @property {string|null} base_url - Per-model base URL (optional)
 */

/**
 * Provider name for API key lookup
 * @typedef {'openai'|'anthropic'|'gemini'|'google'|'groq'|'github'|'github_copilot'|'openrouter'|'exa'|'perplexity'|'ollama'} ProviderName
 */

// =============================================================================
// Constants
// =============================================================================

const DB_NAME = 'canvas-chat';
const DB_VERSION = 3;
const SESSIONS_STORE = 'sessions';
const AGENT_CONFIGS_STORE = 'agentConfigs';
const SIDE_CHATS_STORE = 'sideChats';
const COPILOT_AUTH_KEY = 'canvas-chat-copilot-auth';

/**
 *
 */
class Storage {
    /**
     *
     */
    constructor() {
        this.db = null;
        this.dbReady = this.initDB();
        /** @type {import('./firestore-sync.js').FirestoreSync|null} */
        this._remoteSync = null;
    }

    /**
     * Set the remote sync instance (called when user signs in).
     * @param {import('./firestore-sync.js').FirestoreSync|null} syncInstance
     */
    setRemoteSync(syncInstance) {
        this._remoteSync = syncInstance;
    }

    /**
     * Initialize IndexedDB
     * @returns {Promise<IDBDatabase|null>}
     */
    async initDB() {
        // Check if indexedDB is available (not available in Node.js test environment)
        if (typeof indexedDB === 'undefined') {
            console.warn('[Storage] IndexedDB not available (running in Node.js?)');
            return null;
        }

        return new Promise((resolve, reject) => {
            const request = indexedDB.open(DB_NAME, DB_VERSION);

            request.onerror = () => {
                console.error('Failed to open IndexedDB:', request.error);
                reject(request.error);
            };

            request.onsuccess = () => {
                this.db = request.result;
                resolve(this.db);
            };

            request.onupgradeneeded = (event) => {
                const db = event.target.result;

                // Create sessions store
                if (!db.objectStoreNames.contains(SESSIONS_STORE)) {
                    const store = db.createObjectStore(SESSIONS_STORE, { keyPath: 'id' });
                    store.createIndex('updated_at', 'updated_at', { unique: false });
                    store.createIndex('name', 'name', { unique: false });
                }

                // Create agentConfigs store (DB v2+)
                if (!db.objectStoreNames.contains(AGENT_CONFIGS_STORE)) {
                    const store = db.createObjectStore(AGENT_CONFIGS_STORE, { keyPath: 'id' });
                    store.createIndex('slug', 'slug', { unique: true });
                    store.createIndex('updated_at', 'updated_at', { unique: false });
                }

                if (!db.objectStoreNames.contains(SIDE_CHATS_STORE)) {
                    db.createObjectStore(SIDE_CHATS_STORE);
                }
            };
        });
    }

    /**
     * Ensure DB is ready before operations
     * @returns {IDBDatabase}
     */
    async ensureDB() {
        if (!this.db) {
            await this.dbReady;
        }
        return this.db;
    }

    // --- Session Operations ---

    /**
     * Save a session to IndexedDB
     * @param {Session} session
     * @returns {Promise<Session>}
     */
    async saveSession(session) {
        const db = await this.ensureDB();
        await new Promise((resolve, reject) => {
            const tx = db.transaction(SESSIONS_STORE, 'readwrite');
            const store = tx.objectStore(SESSIONS_STORE);
            const request = store.get(session.id);
            request.onsuccess = () => {
                // Autosaves must preserve the Trash state set by the session picker.
                if (request.result?.deleted_at !== undefined) {
                    session.deleted_at = request.result.deleted_at;
                }
                session.updated_at = Date.now();
                store.put(session);
            };
            tx.oncomplete = () => resolve(undefined);
            tx.onabort = () => reject(tx.error);
        });

        this.syncSession(session);
        return session;
    }

    /**
     * Get a session by ID, hiding sessions in Trash by default.
     * @param {string} id
     * @param {boolean} [includeTrashed]
     * @returns {Promise<Session|null>}
     */
    async getSession(id, includeTrashed = false) {
        const db = await this.ensureDB();
        return new Promise((resolve, reject) => {
            const tx = db.transaction(SESSIONS_STORE, 'readonly');
            const store = tx.objectStore(SESSIONS_STORE);
            const request = store.get(id);

            request.onsuccess = () => {
                const session = request.result;
                resolve(session && (includeTrashed || !session.deleted_at) ? session : null);
            };
            request.onerror = () => reject(request.error);
        });
    }

    /**
     * List sessions in the requested view, sorted by updated_at descending.
     * @param {'active'|'trash'|'all'} [view]
     * @returns {Promise<Session[]>}
     */
    async listSessions(view = 'active') {
        const db = await this.ensureDB();
        return new Promise((resolve, reject) => {
            const tx = db.transaction(SESSIONS_STORE, 'readonly');
            const store = tx.objectStore(SESSIONS_STORE);
            const index = store.index('updated_at');
            const request = index.openCursor(null, 'prev');

            const sessions = [];
            request.onsuccess = (event) => {
                const cursor = event.target.result;
                if (cursor) {
                    if (view === 'all' || Boolean(cursor.value.deleted_at) === (view === 'trash')) {
                        sessions.push(cursor.value);
                    }
                    cursor.continue();
                } else {
                    resolve(sessions);
                }
            };
            request.onerror = () => reject(request.error);
        });
    }

    /**
     * Move a session to or from Trash while retaining its graph and side chat.
     * @param {string} id
     * @param {boolean} trashed
     * @returns {Promise<boolean>} Whether the session exists
     */
    async setSessionTrashed(id, trashed) {
        const db = await this.ensureDB();
        const changedSession = await new Promise((resolve, reject) => {
            const tx = db.transaction(SESSIONS_STORE, 'readwrite');
            const store = tx.objectStore(SESSIONS_STORE);
            const request = store.get(id);
            request.onsuccess = () => {
                const session = request.result;
                if (!session || Boolean(session.deleted_at) === trashed) return;
                session.updated_at = Date.now();
                session.deleted_at = trashed ? session.updated_at : null;
                store.put(session);
            };
            tx.oncomplete = () => resolve(request.result);
            tx.onabort = () => reject(tx.error);
        });
        if (changedSession) this.syncSession(changedSession);
        return Boolean(changedSession);
    }

    /** @param {Session} session */
    syncSession(session) {
        this._remoteSync?.saveSession(session).catch((err) => {
            console.warn('[Storage] Remote sync error:', err);
        });
    }

    /**
     * @param {string} sessionId
     * @returns {Promise<import('./side-chat.js').SideChatTurn[]>}
     */
    async getSideChat(sessionId) {
        const db = await this.ensureDB();
        return new Promise((resolve, reject) => {
            const request = db.transaction(SIDE_CHATS_STORE).objectStore(SIDE_CHATS_STORE).get(sessionId);
            request.onsuccess = () => resolve(request.result || []);
            request.onerror = () => reject(request.error);
        });
    }

    /**
     * @param {string} sessionId
     * @param {import('./side-chat.js').SideChatTurn[]} turns
     * @returns {Promise<void>} Resolves when the transcript update commits.
     */
    async saveSideChat(sessionId, turns) {
        const db = await this.ensureDB();
        return new Promise((resolve, reject) => {
            const tx = db.transaction(SIDE_CHATS_STORE, 'readwrite');
            const store = tx.objectStore(SIDE_CHATS_STORE);
            if (turns.length) store.put(turns, sessionId);
            else store.delete(sessionId);
            tx.oncomplete = () => resolve(undefined);
            tx.onabort = () => reject(tx.error);
        });
    }

    // --- Agent Configs (IndexedDB, DB v2+) ---

    /**
     * Slash command slugs that are reserved by built-in features and
     * cannot be used for user-defined agents.
     * @type {string[]}
     */
    static RESERVED_AGENT_SLUGS = [
        'committee', 'matrix', 'factcheck', 'search', 'research', 'note',
        'git', 'youtube', 'fetch', 'image', 'deep-research', 'branch',
        'perplexity', 'perplexity-pro', 'perplexity-research',
        'perplexity-agent', 'perplexity-search', 'agent',
    ];

    /**
     * List all saved agent configs, sorted by updated_at descending.
     * @returns {Promise<Array>}
     */
    async getAgentConfigs() {
        const db = await this.ensureDB();
        if (!db || !db.objectStoreNames.contains(AGENT_CONFIGS_STORE)) return [];
        return new Promise((resolve, reject) => {
            const tx = db.transaction(AGENT_CONFIGS_STORE, 'readonly');
            const store = tx.objectStore(AGENT_CONFIGS_STORE);
            const index = store.index('updated_at');
            const request = index.openCursor(null, 'prev');
            const configs = [];
            request.onsuccess = (event) => {
                const cursor = event.target.result;
                if (cursor) {
                    configs.push(cursor.value);
                    cursor.continue();
                } else {
                    resolve(configs);
                }
            };
            request.onerror = () => reject(request.error);
        });
    }

    /**
     * Save (insert or update) an agent config. Validates slug uniqueness
     * and rejects reserved built-in slugs.
     * @param {Object} config
     * @returns {Promise<Object>}
     */
    async saveAgentConfig(config) {
        if (!config?.id) throw new Error('Agent config must have an id');
        if (!config.slug) throw new Error('Agent config must have a slug');
        const slug = String(config.slug).toLowerCase().trim();
        if (Storage.RESERVED_AGENT_SLUGS.includes(slug)) {
            throw new Error(`Slug "/${slug}" is reserved by a built-in command`);
        }
        config.slug = slug;
        config.updated_at = Date.now();

        const db = await this.ensureDB();
        const existing = await this.getAgentConfigs();
        const conflict = existing.find((c) => c.slug === slug && c.id !== config.id);
        if (conflict) {
            throw new Error(`Slug "/${slug}" is already used by "${conflict.name}"`);
        }

        return new Promise((resolve, reject) => {
            const tx = db.transaction(AGENT_CONFIGS_STORE, 'readwrite');
            const store = tx.objectStore(AGENT_CONFIGS_STORE);
            const request = store.put(config);
            request.onsuccess = () => resolve(config);
            request.onerror = () => reject(request.error);
        });
    }

    /**
     * Delete an agent config by id.
     * @param {string} id
     * @returns {Promise<void>}
     */
    async deleteAgentConfig(id) {
        const db = await this.ensureDB();
        return new Promise((resolve, reject) => {
            const tx = db.transaction(AGENT_CONFIGS_STORE, 'readwrite');
            const store = tx.objectStore(AGENT_CONFIGS_STORE);
            const request = store.delete(id);
            request.onsuccess = () => resolve();
            request.onerror = () => reject(request.error);
        });
    }

    // --- Export/Import ---

    /**
     * Export session to JSON file (.canvaschat)
     * @param {Session} session
     * @returns {void}
     */
    exportSession(session) {
        const exportData = {
            version: 1,
            exported_at: new Date().toISOString(),
            ...session,
        };

        const blob = new Blob([JSON.stringify(exportData, null, 2)], { type: 'application/json' });
        const url = URL.createObjectURL(blob);

        const a = document.createElement('a');
        a.href = url;
        a.download = `${session.name || 'session'}-${Date.now()}.canvaschat`;
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
        URL.revokeObjectURL(url);
    }

    /**
     * Export all sessions to a single JSON file (.canvaschat-backup)
     * @returns {Promise<void>}
     */
    async exportAllSessions() {
        const sessions = await this.listSessions('all');

        if (sessions.length === 0) {
            alert('No sessions to export');
            return;
        }

        const exportData = {
            version: 1,
            type: 'backup',
            exported_at: new Date().toISOString(),
            session_count: sessions.length,
            sessions: sessions,
        };

        const blob = new Blob([JSON.stringify(exportData, null, 2)], { type: 'application/json' });
        const url = URL.createObjectURL(blob);

        const a = document.createElement('a');
        a.href = url;
        a.download = `canvas-chat-backup-${Date.now()}.canvaschat-backup`;
        document.body.appendChild(a);
        a.click();
        document.body.removeChild(a);
        URL.revokeObjectURL(url);
    }

    /**
     * Import all sessions from a backup file (.canvaschat-backup)
     * @param {File} file
     * @returns {Promise<{imported: number, skipped: number}>}
     */
    async importAllSessions(file) {
        return new Promise((resolve, reject) => {
            const reader = new FileReader();

            reader.onload = async (event) => {
                try {
                    const data = JSON.parse(event.target.result);

                    // Validate structure
                    if (data.type !== 'backup' || !Array.isArray(data.sessions)) {
                        throw new Error('Invalid backup file format');
                    }

                    let imported = 0;
                    let skipped = 0;

                    for (const session of data.sessions) {
                        // Validate each session
                        if (!session.nodes || !session.edges) {
                            skipped++;
                            continue;
                        }

                        // Generate new ID to avoid conflicts
                        const newSession = {
                            ...session,
                            id: crypto.randomUUID(),
                            imported_at: Date.now(),
                        };

                        await this.saveSession(newSession);
                        imported++;
                    }

                    resolve({ imported, skipped });
                } catch (error) {
                    reject(error);
                }
            };

            reader.onerror = () => reject(reader.error);
            reader.readAsText(file);
        });
    }

    /**
     * Import session from .canvaschat file
     * @param {File} file
     * @returns {Promise<Session>}
     */
    async importSession(file) {
        return new Promise((resolve, reject) => {
            const reader = new FileReader();

            reader.onload = async (event) => {
                try {
                    const data = JSON.parse(event.target.result);

                    // Validate structure
                    if (!data.nodes || !data.edges) {
                        throw new Error('Invalid .canvaschat file format');
                    }

                    // Generate new ID to avoid conflicts
                    const session = {
                        ...data,
                        id: crypto.randomUUID(),
                        imported_at: Date.now(),
                        updated_at: Date.now(),
                    };

                    await this.saveSession(session);
                    resolve(session);
                } catch (err) {
                    reject(new Error(`Failed to import: ${err.message}`));
                }
            };

            reader.onerror = () => reject(new Error('Failed to read file'));
            reader.readAsText(file);
        });
    }

    // --- Settings (localStorage) ---

    /**
     * Get API keys from localStorage
     * @returns {ApiKeys}
     */
    getApiKeys() {
        const keys = localStorage.getItem('canvas-chat-api-keys');
        return keys ? JSON.parse(keys) : {};
    }

    /**
     * Save API keys to localStorage
     * @param keys
     */
    saveApiKeys(keys) {
        localStorage.setItem('canvas-chat-api-keys', JSON.stringify(keys));
    }

    /**
     * Get GitHub Copilot auth data
     * @returns {CopilotAuth|null}
     */
    getCopilotAuth() {
        const auth = localStorage.getItem(COPILOT_AUTH_KEY);
        return auth ? JSON.parse(auth) : null;
    }

    /**
     * Save GitHub Copilot auth data
     * @param {CopilotAuth} auth
     */
    saveCopilotAuth(auth) {
        localStorage.setItem(COPILOT_AUTH_KEY, JSON.stringify(auth));
    }

    /**
     * Clear GitHub Copilot auth data
     */
    clearCopilotAuth() {
        localStorage.removeItem(COPILOT_AUTH_KEY);
    }

    /**
     * Get Copilot API key
     * @returns {string|null}
     */
    getCopilotApiKey() {
        return this.getCopilotAuth()?.apiKey || null;
    }

    /**
     * Get Copilot access token
     * @returns {string|null}
     */
    getCopilotAccessToken() {
        return this.getCopilotAuth()?.accessToken || null;
    }

    /**
     * Get Copilot token expiry timestamp (seconds)
     * @returns {number|null}
     */
    getCopilotExpiresAt() {
        return this.getCopilotAuth()?.expiresAt || null;
    }

    /**
     * Check if Copilot auth is expired
     * @returns {boolean}
     */
    isCopilotAuthExpired() {
        const auth = this.getCopilotAuth();
        if (!auth?.expiresAt) {
            return false;
        }
        return auth.expiresAt <= Math.floor(Date.now() / 1000);
    }

    /**
     * Check if Copilot auth is available and not expired
     * @returns {boolean}
     */
    hasCopilotAuth() {
        const auth = this.getCopilotAuth();
        if (!auth?.apiKey) {
            return false;
        }
        if (this.isCopilotAuthExpired()) {
            return false;
        }
        return true;
    }

    /**
     * Map provider name to storage key name.
     * This is the canonical mapping - all other methods should use this.
     * @param {string} provider - Provider name (e.g., "openai", "gemini", "github_copilot")
     * @returns {string} - Storage key name (e.g., "openai", "google", "github")
     */
    _getStorageKeyForProvider(provider) {
        const providerMap = {
            openai: 'openai',
            anthropic: 'anthropic',
            gemini: 'google',
            google: 'google',
            groq: 'groq',
            github: 'github',
            github_copilot: 'github_copilot',
            openrouter: 'openrouter',
            exa: 'exa',
            perplexity: 'perplexity',
        };
        return providerMap[provider.toLowerCase()] || provider.toLowerCase();
    }

    /**
     * Get API key for a specific provider
     * @param {string} provider - Provider name from model ID (e.g., "openai", "gemini")
     * @returns {string|null} - API key or null if not configured
     */
    getApiKeyForProvider(provider) {
        const normalizedProvider = provider.toLowerCase();
        if (normalizedProvider === 'github_copilot') {
            return this.getCopilotApiKey();
        }
        const keys = this.getApiKeys();
        const storageKey = this._getStorageKeyForProvider(provider);
        return keys[storageKey] || null;
    }

    /**
     * Check if any LLM API keys are configured (excludes Exa which is search-only)
     * @returns {boolean} - True if at least one LLM provider key is configured
     */
    hasAnyLLMApiKey() {
        const keys = this.getApiKeys();
        const llmProviders = ['openai', 'anthropic', 'google', 'groq', 'github', 'openrouter'];
        const hasStandardKey = llmProviders.some((provider) => keys[provider] && keys[provider].trim() !== '');
        return hasStandardKey || this.hasCopilotAuth();
    }

    /**
     * Build an API keys dict for a list of models.
     * Used by endpoints that need multiple provider keys (e.g., committee).
     * @param {string[]} modelIds - Array of model IDs (e.g., ["openai/gpt-4o", "anthropic/claude-sonnet-4-20250514"])
     * @returns {Object} - Dict of {storageKey: apiKey} for models that have keys configured
     */
    getApiKeysForModels(modelIds) {
        const apiKeys = {};
        for (const modelId of modelIds) {
            const provider = modelId.split('/')[0];
            const storageKey = this._getStorageKeyForProvider(provider);
            const key = this.getApiKeyForProvider(provider);
            if (key) {
                apiKeys[storageKey] = key;
            }
        }
        return apiKeys;
    }

    /**
     * Check if a provider has an API key configured or doesn't need one
     * @param {string} provider - Provider name from model registry
     * @returns {boolean} - True if model can be used
     */
    hasApiKeyForProvider(provider) {
        const normalizedProvider = provider.toLowerCase();

        // Ollama is only available on localhost (local models, no API key needed)
        if (normalizedProvider === 'ollama') {
            return this.isLocalhost();
        }

        if (normalizedProvider === 'github_copilot') {
            return this.hasCopilotAuth();
        }

        // Use the canonical mapping to get the storage key
        const storageKey = this._getStorageKeyForProvider(normalizedProvider);
        const keys = this.getApiKeys();
        return !!keys[storageKey];
    }

    /**
     * Check if the app is running on localhost
     * @returns {boolean} - True if running locally
     */
    isLocalhost() {
        const hostname = window.location.hostname;
        return hostname === 'localhost' || hostname === '127.0.0.1' || hostname === '0.0.0.0' || hostname === '[::1]';
    }

    /**
     * Get list of providers that have API keys configured
     * @returns {string[]} - List of provider names with keys
     */
    getConfiguredProviders() {
        const keys = this.getApiKeys();
        const configured = [];

        // Include Ollama if on localhost
        if (this.isLocalhost()) {
            configured.push('Ollama');
        }

        // Check each provider
        if (keys.openai) configured.push('OpenAI');
        if (keys.anthropic) configured.push('Anthropic');
        if (keys.google) configured.push('Google');
        if (keys.groq) configured.push('Groq');
        if (keys.github) configured.push('GitHub');
        if (keys.openrouter) configured.push('OpenRouter');
        if (this.hasCopilotAuth()) configured.push('GitHub Copilot');

        return configured;
    }

    /**
     * Get Exa API key
     * @returns {string|null}
     */
    getExaApiKey() {
        const keys = this.getApiKeys();
        return keys.exa || null;
    }

    /**
     * Check if Exa API key is configured
     * @returns {boolean} - True if Exa API key is set and non-empty
     */
    hasExaApiKey() {
        const key = this.getExaApiKey();
        return key && key.trim().length > 0;
    }

    /**
     * Get Perplexity API key
     * @returns {string|null}
     */
    getPerplexityApiKey() {
        const keys = this.getApiKeys();
        return keys.perplexity || null;
    }

    /**
     * Check if Perplexity API key is configured
     * @returns {boolean} - True if Perplexity API key is set and non-empty
     */
    hasPerplexityApiKey() {
        const key = this.getPerplexityApiKey();
        return key && key.trim().length > 0;
    }

    /**
     * Get Google (Gemini) API key
     * @returns {string|null}
     */
    getGoogleApiKey() {
        const keys = this.getApiKeys();
        return keys.google || null;
    }

    /**
     * Check if Google API key is configured
     * @returns {boolean} - True if Google API key is set and non-empty
     */
    hasGoogleApiKey() {
        const key = this.getGoogleApiKey();
        return key && key.trim().length > 0;
    }

    /**
     * Get the currently selected model
     * @returns {string}
     */
    getCurrentModel() {
        return localStorage.getItem('canvas-chat-model') || 'openai/gpt-6-luna';
    }

    /**
     * Save the currently selected model
     * @param model
     */
    setCurrentModel(model) {
        localStorage.setItem('canvas-chat-model', model);
    }

    /**
     * Get the fast/cheap model used for titles & summaries.
     * @returns {string}
     */
    getFastModel() {
        return localStorage.getItem('canvas-chat-fast-model') || 'openai/gpt-6-luna';
    }

    /**
     * Set the fast/cheap model. Pass empty/null to clear (falls back to default).
     * @param {string|null} model
     */
    setFastModel(model) {
        if (model && model.trim()) {
            localStorage.setItem('canvas-chat-fast-model', model.trim());
        } else {
            localStorage.removeItem('canvas-chat-fast-model');
        }
    }

    /**
     * Get the last active session ID
     * @returns {string|null}
     */
    getLastSessionId() {
        return localStorage.getItem('canvas-chat-last-session');
    }

    /**
     * Save the last active session ID
     * @param id
     */
    setLastSessionId(id) {
        localStorage.setItem('canvas-chat-last-session', id);
    }

    /**
     * Get the custom base URL for LLM proxy
     * @returns {string|null}
     */
    getBaseUrl() {
        return localStorage.getItem('canvas-chat-base-url') || null;
    }

    /**
     * Save the custom base URL for LLM proxy
     * @param url
     */
    setBaseUrl(url) {
        if (url) {
            localStorage.setItem('canvas-chat-base-url', url);
        } else {
            localStorage.removeItem('canvas-chat-base-url');
        }
    }

    /**
     * Get recently used models for committee pre-selection
     * @returns {string[]} - Array of model IDs, most recent first
     */
    getRecentModels() {
        const data = localStorage.getItem('canvas-chat-recent-models');
        return data ? JSON.parse(data) : [];
    }

    /**
     * Add a model to the recently used list
     * @param {string} modelId - The model ID to add
     */
    addRecentModel(modelId) {
        const recent = this.getRecentModels();

        // Remove if already exists (will re-add at front)
        const filtered = recent.filter((id) => id !== modelId);

        // Add to front
        filtered.unshift(modelId);

        // Keep only last 10
        const trimmed = filtered.slice(0, 10);

        localStorage.setItem('canvas-chat-recent-models', JSON.stringify(trimmed));
    }

    /**
     * Get flashcard grading strictness level
     * @returns {string} - 'lenient', 'medium', or 'strict' (default: 'medium')
     */
    getFlashcardStrictness() {
        return localStorage.getItem('canvas-chat-flashcard-strictness') || 'medium';
    }

    /**
     * Set flashcard grading strictness level
     * @param {string} value - 'lenient', 'medium', or 'strict'
     */
    setFlashcardStrictness(value) {
        localStorage.setItem('canvas-chat-flashcard-strictness', value);
    }

    /**
     *
     */
    getThinkingEnabled() {
        return localStorage.getItem('canvas-chat-thinking-enabled') === 'true';
    }

    /**
     *
     * @param value
     */
    setThinkingEnabled(value) {
        localStorage.setItem('canvas-chat-thinking-enabled', value ? 'true' : 'false');
    }

    /**
     *
     */
    getThinkingEffort() {
        return localStorage.getItem('canvas-chat-thinking-effort') || 'medium';
    }

    /**
     *
     * @param value
     */
    setThinkingEffort(value) {
        localStorage.setItem('canvas-chat-thinking-effort', value);
    }

    /**
     * Derived getter used by buildLLMRequest — returns effort string or 'none'.
     * @returns {string} - 'none', 'low', 'medium', 'high', or 'xhigh'
     */
    getReasoningEffort() {
        if (!this.getThinkingEnabled()) return 'none';
        return this.getThinkingEffort();
    }

    /**
     * Get temperature value for LLM requests
     * @returns {number|null} - User-set temperature (0-2), or null when unset
     *   (meaning: let the provider use its own native default)
     */
    getTemperature() {
        const value = localStorage.getItem('canvas-chat-temperature');
        return value !== null ? parseFloat(value) : null;
    }

    /**
     * Set temperature value for LLM requests
     * @param {number} value - Temperature value between 0 and 2
     */
    setTemperature(value) {
        localStorage.setItem('canvas-chat-temperature', value.toString());
    }

    /**
     * Clear the temperature override so the provider's default is used.
     */
    clearTemperature() {
        localStorage.removeItem('canvas-chat-temperature');
    }

    /**
     * Get whether tool calling is enabled
     * @returns {boolean} - True if tools are enabled (default: false)
     */
    getToolsEnabled() {
        return localStorage.getItem('canvas-chat-tools-enabled') === 'true';
    }

    /**
     * Set whether tool calling is enabled
     * @param {boolean} value - True to enable tools
     */
    setToolsEnabled(value) {
        localStorage.setItem('canvas-chat-tools-enabled', value ? 'true' : 'false');
    }

    /**
     * Get the list of enabled tool IDs
     * @returns {string[]|null} - Array of tool IDs, or null for all tools
     */
    getEnabledTools() {
        const data = localStorage.getItem('canvas-chat-enabled-tools');
        return data ? JSON.parse(data) : null;
    }

    /**
     * Set the list of enabled tool IDs
     * @param {string[]|null} toolIds - Array of tool IDs, or null for all tools
     */
    setEnabledTools(toolIds) {
        if (toolIds === null) {
            localStorage.removeItem('canvas-chat-enabled-tools');
        } else {
            localStorage.setItem('canvas-chat-enabled-tools', JSON.stringify(toolIds));
        }
    }

    // --- Custom Models (localStorage) ---

    /**
     * Model ID validation pattern: provider/model-name
     * Examples: openai/gpt-4.1-mini, ollama_chat/llama3.1, my-proxy/qwen2.5-72b
     */
    static MODEL_ID_PATTERN = /^[a-z0-9_-]+\/[a-z0-9._-]+$/i;

    /**
     * Get user-defined custom models from localStorage
     * @returns {Array<{id: string, name: string, provider: string, context_window: number, base_url: string|null}>}
     */
    getCustomModels() {
        const data = localStorage.getItem('canvas-chat-custom-models');
        return data ? JSON.parse(data) : [];
    }

    /**
     * Save a custom model to localStorage.
     * If a model with the same ID exists, it will be updated.
     * @param {Object} model - Model configuration
     * @param {string} model.id - LiteLLM-compatible model ID (e.g., "openai/gpt-4.1-mini")
     * @param {string} [model.name] - Display name (defaults to model.id)
     * @param {number} [model.context_window] - Context window size (defaults to 128000)
     * @param {string} [model.base_url] - Per-model base URL (defaults to null, uses global)
     * @returns {Object} - The saved model object
     * @throws {Error} - If model ID is invalid
     */
    saveCustomModel(model) {
        // Validate model ID format (provider/model-name)
        if (!model.id || !Storage.MODEL_ID_PATTERN.test(model.id)) {
            throw new Error('Model ID must be in format: provider/model-name');
        }

        const models = this.getCustomModels();

        // Check if model already exists (update) or is new (add)
        const existingIndex = models.findIndex((m) => m.id === model.id);

        const customModel = {
            id: model.id,
            name: model.name || model.id, // Default to ID if no name
            provider: 'Custom',
            context_window: model.context_window || 128000,
            base_url: model.base_url || null,
        };

        if (existingIndex >= 0) {
            models[existingIndex] = customModel;
        } else {
            models.push(customModel);
        }

        localStorage.setItem('canvas-chat-custom-models', JSON.stringify(models));
        return customModel;
    }

    /**
     * Delete a custom model by ID
     * @param {string} modelId - The model ID to delete
     * @returns {boolean} - True if a model was deleted, false if not found
     */
    deleteCustomModel(modelId) {
        const models = this.getCustomModels();
        const filtered = models.filter((m) => m.id !== modelId);
        localStorage.setItem('canvas-chat-custom-models', JSON.stringify(filtered));
        return filtered.length < models.length;
    }

    /**
     * Get non-sensitive settings suitable for remote sync.
     * Excludes API keys and auth tokens.
     * @returns {Object}
     */
    getSyncableSettings() {
        return {
            temperature: this.getTemperature(),
            reasoningEffort: this.getReasoningEffort(),
            toolsEnabled: this.getToolsEnabled(),
            enabledTools: this.getEnabledTools(),
            flashcardStrictness: this.getFlashcardStrictness(),
            recentModels: this.getRecentModels(),
            customModels: this.getCustomModels(),
            apiKeys: this.getApiKeys(),
        };
    }

    /**
     * Apply settings received from remote sync.
     * Only applies non-sensitive preferences.
     * @param {Object} settings
     */
    applySyncedSettings(settings) {
        if (settings.temperature !== undefined) {
            if (settings.temperature === null) this.clearTemperature();
            else this.setTemperature(settings.temperature);
        }
        if (settings.reasoningEffort !== undefined) this.setReasoningEffort(settings.reasoningEffort);
        if (settings.toolsEnabled !== undefined) this.setToolsEnabled(settings.toolsEnabled);
        if (settings.enabledTools !== undefined) this.setEnabledTools(settings.enabledTools);
        if (settings.flashcardStrictness !== undefined) this.setFlashcardStrictness(settings.flashcardStrictness);
        if (settings.customModels && Array.isArray(settings.customModels)) {
            localStorage.setItem('canvas-chat-custom-models', JSON.stringify(settings.customModels));
        }
        if (settings.apiKeys && typeof settings.apiKeys === 'object') {
            this.saveApiKeys(settings.apiKeys);
        }
    }

    /**
     * Get base URL for a specific model.
     * Custom models may have per-model base URLs that override the global setting.
     * @param {string} modelId - The model ID
     * @returns {string|null} - Base URL to use, or null if none configured
     */
    getBaseUrlForModel(modelId) {
        // Check if this is a custom model with per-model base_url
        const customModels = this.getCustomModels();
        const customModel = customModels.find((m) => m.id === modelId);

        if (customModel && customModel.base_url) {
            return customModel.base_url;
        }

        // Fall back to global base URL
        return this.getBaseUrl();
    }
}

// Export class and singleton instance
const storage = new Storage();

export { Storage, storage };
