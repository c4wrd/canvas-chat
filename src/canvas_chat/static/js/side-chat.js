/**
 * A local, per-canvas conversation with optional snapshots of selected nodes.
 */

import { buildMessagesForApi, formatUserError } from './utils.js';

/**
 * @typedef {{ id: string, label: string, content: string, imageData?: string, mimeType?: string }} SideChatSource
 * @typedef {{ prompt: string, sources: SideChatSource[], answer: string, status: 'pending'|'complete'|'stopped'|'error' }} SideChatTurn
 * @typedef {import('./chat.js').ChatMessage} ChatMessage
 * @typedef {{
 *     getSelection: () => SideChatSource[],
 *     locateNode: (id: string) => void,
 *     getModelLabel: () => string,
 *     chooseModel: (trigger: HTMLElement) => void,
 *     stream: (messages: ChatMessage[], signal: AbortSignal, onChunk: (chunk: string) => void) => Promise<void>,
 *     load: (id: string) => Promise<SideChatTurn[]>,
 *     save: (id: string, turns: SideChatTurn[]) => Promise<unknown>,
 *     renderMarkdown: (text: string) => string,
 *     onOpen: () => void,
 * }} SideChatOptions
 */

const SIDE_CHAT_LAYOUT_KEY = 'canvas-chat-side-chat-layout';

/**
 * @param {SideChatTurn[]} turns
 * @returns {ChatMessage[]} The model conversation, including the original sources.
 */
export function buildSideChatMessages(turns) {
    return turns.flatMap((turn) => {
        const sources = turn.sources.map(({ label, content }) => ({ label, content }));
        const content = sources.length
            ? 'Selected canvas nodes (reference material):\n' +
              JSON.stringify(sources, null, 2) +
              '\n\nMessage:\n' +
              turn.prompt
            : turn.prompt;
        const images = turn.sources.filter((source) => source.imageData);
        const messages = buildMessagesForApi([...images, { role: 'user', content }]);
        if (turn.answer) messages.push({ role: 'assistant', content: turn.answer });
        return messages;
    });
}

/**
 * Copy the formatting produced by the shared Markdown renderer into a fresh DOM.
 * Model output may contain raw HTML, so only copy supported elements and links.
 * @param {HTMLElement} target
 * @param {string} html
 */
function renderSafeMarkdown(target, html) {
    const parsed = document.createElement('template');
    parsed.innerHTML = html;
    const allowed = new Set([
        'p',
        'br',
        'strong',
        'em',
        'del',
        'blockquote',
        'ol',
        'ul',
        'li',
        'pre',
        'code',
        'a',
        'h1',
        'h2',
        'h3',
        'h4',
        'h5',
        'h6',
        'hr',
        'table',
        'thead',
        'tbody',
        'tr',
        'th',
        'td',
    ]);
    /**
     * @param {Node} source
     * @param {Node} destination
     */
    function copy(source, destination) {
        for (const child of source.childNodes) {
            if (child.nodeType === Node.TEXT_NODE) {
                destination.appendChild(document.createTextNode(child.textContent || ''));
            } else if (child instanceof Element) {
                const tag = child.localName;
                if (child.classList.contains('katex')) {
                    destination.appendChild(
                        document.createTextNode(child.querySelector('annotation')?.textContent || '')
                    );
                    continue;
                }
                if (['script', 'style', 'svg', 'math'].includes(tag)) continue;
                if (!allowed.has(tag)) {
                    copy(child, destination);
                    continue;
                }
                const element = document.createElement(tag);
                if (element instanceof HTMLAnchorElement) {
                    const href = child.getAttribute('href') || '';
                    if (/^https?:\/\//i.test(href)) {
                        element.href = href;
                        element.target = '_blank';
                        element.rel = 'noopener noreferrer';
                    }
                }
                copy(child, element);
                destination.appendChild(element);
            }
        }
    }
    const fragment = document.createDocumentFragment();
    copy(parsed.content, fragment);
    target.replaceChildren(fragment);
}

/**
 *
 */
export class SideChat {
    /** @param {SideChatOptions} options */
    constructor(options) {
        this.options = options;
        this.panel = /** @type {HTMLElement} */ (document.querySelector('#side-chat'));
        this.toggle = /** @type {HTMLButtonElement} */ (document.querySelector('#side-chat-toggle'));
        /** @type {string|null} */
        this.sessionId = null;
        /** @type {SideChatTurn[]} */
        this.turns = [];
        /** @type {AbortController|null} */
        this.request = null;
        this.loading = false;
        this.error = '';
        this.saveError = '';
        this.loadError = '';
        this.floating = false;
        this.offset = { x: 0, y: 0 };
        this.history = this.element('[data-chat-history]');
        this.messages = this.element('[data-chat-messages]');
        this.input = /** @type {HTMLTextAreaElement} */ (this.element('[data-chat-input]'));
        this.context = /** @type {HTMLInputElement} */ (this.element('[data-chat-context]'));
        this.model = this.element('[data-chat-model]');
        this.send = /** @type {HTMLButtonElement} */ (this.element('[data-chat-send]'));
        this.newChat = /** @type {HTMLButtonElement} */ (this.element('[data-chat-new]'));
        this.mode = this.element('[data-chat-mode]');
        this.reset = this.element('[data-chat-reset]');
        this.stop = this.element('[data-chat-stop]');

        this.toggle.addEventListener('click', () => this.setVisible(this.panel.hidden, true));
        this.element('[data-chat-close]').addEventListener('click', () => this.setVisible(false, true));
        this.mode.addEventListener('click', () => {
            this.floating = !this.floating;
            this.applyLayout();
        });
        this.context.addEventListener('change', () => this.refreshContext());
        this.model.addEventListener('click', () => this.options.chooseModel(this.model));
        this.stop.addEventListener('click', () => {
            this.request?.abort();
            this.input.focus();
        });
        this.element('[data-chat-retry]').addEventListener('click', () => {
            const turn = this.turns.at(-1);
            if (turn && !this.request && this.options.getModelLabel()) {
                this.input.focus();
                this.start(turn);
            }
        });

        this.newChat.addEventListener('click', () => {
            this.reset.hidden = false;
            this.element('[data-chat-cancel]').focus();
        });
        this.element('[data-chat-cancel]').addEventListener('click', () => this.cancelReset());
        this.element('[data-chat-clear]').addEventListener('click', () => {
            this.turns = [];
            this.error = '';
            this.reset.hidden = true;
            this.persist();
            this.renderHistory();
            this.refreshControls();
            this.input.focus();
        });

        this.panel.querySelector('form')?.addEventListener('submit', (event) => {
            event.preventDefault();
            this.submit();
        });
        this.panel.addEventListener('keydown', (event) => {
            event.stopPropagation();
            if (event.key === 'Escape') {
                if (!this.reset.hidden) this.cancelReset();
                else this.setVisible(false, true);
            }
            if (event.target === this.input && event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
                event.preventDefault();
                this.submit();
            }
        });

        this.setupDrag();
        try {
            const preference = localStorage.getItem(SIDE_CHAT_LAYOUT_KEY);
            this.floating = preference?.endsWith('floating') ?? false;
            this.setVisible(preference?.startsWith('open-') ?? false);
        } catch {
            this.applyLayout();
        }
    }

    /**
     * @param {string} selector
     * @returns {HTMLElement} An element in the side chat panel.
     */
    element(selector) {
        return /** @type {HTMLElement} */ (this.panel.querySelector(selector));
    }

    /** @returns {boolean} Whether the side chat panel is open. */
    get visible() {
        return !this.panel.hidden;
    }

    /**
     * @param {boolean} visible
     * @param {boolean} [focus]
     */
    setVisible(visible, focus = false) {
        this.panel.hidden = !visible;
        this.toggle.setAttribute('aria-expanded', String(visible));
        this.applyLayout();
        if (visible) {
            this.options.onOpen();
            this.refreshContext();
            this.refreshControls();
            this.history.scrollTop = this.history.scrollHeight;
        }
        if (focus) (visible ? this.input : this.toggle).focus();
    }

    /**
     *
     */
    applyLayout() {
        const mode = this.floating ? 'floating' : 'docked';
        this.panel.dataset.mode = mode;
        document.documentElement.classList.toggle('side-chat-open', this.visible);
        document.documentElement.classList.toggle('side-chat-docked', this.visible && !this.floating);
        this.mode.textContent = this.floating ? 'Dock' : 'Float';
        this.mode.title = this.floating ? 'Dock side chat to the workspace' : 'Float side chat over the canvas';
        if (this.visible && this.floating) this.move(0, 0);
        try {
            localStorage.setItem(SIDE_CHAT_LAYOUT_KEY, (this.visible ? 'open-' : 'closed-') + mode);
        } catch {
            // Layout still works when browser storage is unavailable.
        }
    }

    /**
     *
     */
    setupDrag() {
        const header = this.element('.side-chat-header');
        /** @type {{ id: number, x: number, y: number } | null} */
        let drag = null;
        header.addEventListener('pointerdown', (event) => {
            if (
                !this.floating ||
                event.button !== 0 ||
                (event.target instanceof Element && event.target.closest('button'))
            )
                return;
            drag = { id: event.pointerId, x: event.clientX, y: event.clientY };
            header.setPointerCapture(event.pointerId);
        });
        header.addEventListener('pointermove', (event) => {
            if (drag?.id !== event.pointerId) return;
            this.move(event.clientX - drag.x, event.clientY - drag.y);
            drag.x = event.clientX;
            drag.y = event.clientY;
        });
        header.addEventListener('lostpointercapture', () => {
            drag = null;
        });
        new ResizeObserver(() => {
            if (this.visible && this.floating) this.move(0, 0);
        }).observe(this.panel);
        window.addEventListener('resize', () => {
            if (this.visible && this.floating) this.move(0, 0);
        });
    }

    /**
     * @param {number} dx
     * @param {number} dy
     */
    move(dx, dy) {
        const rect = this.panel.getBoundingClientRect();
        const top = document.getElementById('toolbar')?.getBoundingClientRect().bottom || 0;
        const bottom =
            document.getElementById('chat-input-container')?.getBoundingClientRect().top || window.innerHeight;
        this.offset.x += Math.max(8 - rect.left, Math.min(dx, window.innerWidth - 8 - rect.right));
        this.offset.y += Math.max(top + 8 - rect.top, Math.min(dy, bottom - 8 - rect.bottom));
        this.panel.style.setProperty('--side-chat-x', this.offset.x + 'px');
        this.panel.style.setProperty('--side-chat-y', this.offset.y + 'px');
    }

    /** @param {string} id */
    async setSession(id) {
        const previousTurn = this.turns.at(-1);
        if (this.request && previousTurn) {
            previousTurn.status = 'stopped';
            this.persist();
        }
        this.request?.abort();
        this.request = null;
        this.sessionId = id;
        this.turns = [];
        this.loading = true;
        this.error = '';
        this.saveError = '';
        this.loadError = '';
        this.input.value = '';
        this.context.checked = true;
        this.reset.hidden = true;
        this.renderHistory();
        this.refreshContext();
        this.refreshControls();
        // A unique token also covers switching A → B → A during an IndexedDB read.
        const load = this.options.load(id);
        this.sessionLoad = load;
        try {
            const turns = await load;
            if (this.sessionLoad !== load) return;
            this.turns = turns;
            for (const turn of turns) {
                if (turn.status === 'pending') turn.status = 'stopped';
            }
        } catch {
            if (this.sessionLoad !== load) return;
            this.loadError = 'Couldn’t load this conversation. Reopen the canvas to try again.';
        }
        this.loading = false;
        this.renderHistory();
        this.refreshControls();
        this.history.scrollTop = this.history.scrollHeight;
    }

    /** @param {string} id */
    discardSession(id) {
        if (this.sessionId !== id) return;
        this.sessionLoad = null;
        this.request?.abort();
        this.request = null;
        this.sessionId = null;
        this.turns = [];
        this.renderHistory();
        this.refreshControls();
    }

    /**
     *
     */
    refreshContext() {
        const sources = this.context.checked ? this.options.getSelection() : [];
        this.element('[data-chat-count]').textContent = sources.length ? '(' + sources.length + ')' : '';
        const list = this.element('[data-chat-sources]');
        list.replaceChildren();
        list.hidden = !sources.length;
        for (const source of sources) {
            const button = document.createElement('button');
            button.type = 'button';
            button.textContent = source.label;
            button.title = 'Locate ' + source.label;
            button.addEventListener('click', () => this.options.locateNode(source.id));
            list.append(button);
        }
        this.input.placeholder = sources.length ? 'Ask about the selected nodes…' : 'Ask anything…';
    }

    /**
     *
     */
    refreshControls() {
        const label = this.options.getModelLabel();
        this.model.textContent = label || 'Choose model';
        this.model.title = label ? 'Change model · ' + label : 'Choose a model';
        const turn = this.turns.at(-1);
        this.send.disabled = Boolean(this.request || this.loading || this.loadError || !this.sessionId);
        this.stop.hidden = !this.request;
        this.newChat.disabled = this.send.disabled || !this.turns.length;
        this.element('[data-chat-retry]').hidden = Boolean(
            this.send.disabled || !label || !turn || (turn.status !== 'error' && turn.status !== 'stopped')
        );
        this.element('[data-chat-status]').textContent = [
            this.loading ? 'Loading conversation…' : '',
            this.request ? 'Generating reply…' : '',
            this.loadError || this.error || (!label ? 'Choose a model to start chatting.' : ''),
            this.saveError,
        ]
            .filter(Boolean)
            .join(' ');
    }

    /**
     *
     */
    cancelReset() {
        this.reset.hidden = true;
        this.newChat.focus();
    }

    /**
     *
     */
    submit() {
        const prompt = this.input.value.trim();
        if (!prompt || this.send.disabled) return;
        if (!this.options.getModelLabel()) {
            this.options.chooseModel(this.model);
            return;
        }
        const sources = this.context.checked ? this.options.getSelection() : [];
        /** @type {SideChatTurn} */
        const turn = { prompt, sources, answer: '', status: 'pending' };
        this.turns.push(turn);
        this.input.value = '';
        this.input.focus();
        this.start(turn);
    }

    /** @param {SideChatTurn} turn */
    async start(turn) {
        const controller = new AbortController();
        this.request = controller;
        this.reset.hidden = true;
        this.error = '';
        turn.status = 'pending';
        turn.answer = '';
        this.persist();
        this.renderHistory();
        const reply = this.messages.lastElementChild?.querySelector('[data-reply]');
        this.history.scrollTop = this.history.scrollHeight;
        this.refreshControls();

        try {
            await this.options.stream(buildSideChatMessages(this.turns), controller.signal, (chunk) => {
                if (this.request !== controller || controller.signal.aborted) return;
                const follow = this.history.scrollHeight - this.history.scrollTop - this.history.clientHeight < 48;
                turn.answer += chunk;
                if (reply) reply.textContent = turn.answer;
                if (follow) this.history.scrollTop = this.history.scrollHeight;
            });
            if (this.request !== controller) return;
            if (controller.signal.aborted) turn.status = 'stopped';
            else if (!turn.answer.trim()) throw new Error('The model returned an empty reply.');
            else turn.status = 'complete';
        } catch (error) {
            if (this.request !== controller) return;
            turn.status = controller.signal.aborted ? 'stopped' : 'error';
            if (turn.status === 'error')
                this.error = formatUserError(String(error instanceof Error ? error.message : error)).description;
        } finally {
            if (this.request === controller) {
                this.request = null;
                this.persist();
                const follow = this.history.scrollHeight - this.history.scrollTop - this.history.clientHeight < 48;
                this.renderTurn(this.messages.lastElementChild, turn);
                if (follow) this.history.scrollTop = this.history.scrollHeight;
                this.refreshControls();
            }
        }
    }

    /**
     *
     */
    persist() {
        const id = this.sessionId;
        if (!id) return;
        const turns = structuredClone(this.turns);
        this.options
            .save(id, turns)
            .then(() => {
                if (this.sessionId === id && this.saveError) {
                    this.saveError = '';
                    this.refreshControls();
                }
            })
            .catch(() => {
                if (this.sessionId === id) {
                    this.saveError = 'Changes couldn’t be saved on this browser.';
                    this.refreshControls();
                }
            });
    }

    /**
     *
     */
    renderHistory() {
        this.element('[data-chat-empty]').hidden = this.loading || Boolean(this.turns.length);
        this.messages.replaceChildren();
        for (const turn of this.turns) {
            const element = document.createElement('article');
            element.className = 'side-chat-turn';
            this.renderTurn(element, turn);
            this.messages.append(element);
        }
    }

    /**
     * @param {Element|null} element
     * @param {SideChatTurn} turn
     */
    renderTurn(element, turn) {
        if (!element) return;
        const prompt = document.createElement('div');
        prompt.className = 'side-chat-prompt';
        const text = document.createElement('p');
        text.textContent = turn.prompt;
        prompt.append(text);
        if (turn.sources.length) {
            const sources = document.createElement('p');
            sources.className = 'side-chat-used';
            sources.textContent = 'Context · ' + turn.sources.map((source) => source.label).join(', ');
            prompt.append(sources);
        }

        const reply = document.createElement('div');
        reply.dataset.reply = '';
        reply.setAttribute('aria-label', 'Assistant reply');
        if (turn.status === 'pending') reply.textContent = turn.answer;
        else if (turn.answer) renderSafeMarkdown(reply, this.options.renderMarkdown(turn.answer));

        element.replaceChildren(prompt, reply);
        if (turn.status === 'stopped' || turn.status === 'error') {
            const status = document.createElement('p');
            status.className = 'side-chat-used';
            status.textContent = turn.status === 'stopped' ? 'Reply stopped' : 'Reply interrupted';
            element.append(status);
        }
    }
}
