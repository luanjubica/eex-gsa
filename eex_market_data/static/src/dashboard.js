/** @odoo-module **/
import { registry } from '@web/core/registry';
import { useService } from '@web/core/utils/hooks';
import { Component, onWillStart, onWillDestroy, onWillUnmount, onWillUpdateProps, useState } from '@odoo/owl';

const priceFormatter = new Intl.NumberFormat(undefined, { maximumFractionDigits: 4 });
const volumeFormatter = new Intl.NumberFormat(undefined, { maximumFractionDigits: 2 });
const percentFormatter = new Intl.NumberFormat(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const VOLUME_FIELDS = new Set(['volume', 'prev_volume', 'hist_volume', 'bid_size', 'ask_size', 'trade_size',
    'open_interest', 'lot_size']);
// Open boards ask Odoo every few seconds whether anything changed (one cheap
// query) and reload only when it did. The full reload at the configured board
// interval still runs so stale/previous-day statuses age correctly.
const CHANGE_CHECK_MS = 5000;

/** Countdown with its own state, so ticking never re-renders the table. */
export class EexCheckTimer extends Component {
    setup() {
        this.state = useState({ seconds: 0, progress: 0 });
        this.update(this.props);
        this.timer = setInterval(() => this.update(this.props), 1000);
        onWillUpdateProps((nextProps) => this.update(nextProps));
        onWillUnmount(() => clearInterval(this.timer));
    }
    update({ nextAt, duration }) {
        const remaining = Math.max(0, nextAt - Date.now());
        this.state.seconds = Math.ceil(remaining / 1000);
        this.state.progress = duration ? Math.min(100, Math.round(100 * (duration - remaining) / duration)) : 0;
    }
}
EexCheckTimer.template = 'eex_market_data.CheckTimer';
EexCheckTimer.props = ['nextAt', 'duration', 'busy', 'interval'];

export class EexDashboard extends Component {
    setup() {
        this.orm = useService('orm');
        this.action = useService('action');
        this.notification = useService('notification');
        this.state = useState({
            data: null, error: '', busy: false, changedCells: {}, nextAt: 0, duration: 0, collapsed: {},
        });
        this.version = null;
        this.nextChangeCheck = 0;
        this.selected = this.props.action.params?.watchlist_id || false;
        this.requestedWatchlist = this.selected;
        this.alive = true;
        this.reloadQueued = false;
        this.channels = new Set();
        this.pendingMarkets = new Set();
        this.deltaPending = false;
        this.bus = useService('bus_service');
        this.onPrices = ({ detail }) => {
            for (const { type, payload } of detail) {
                if (type === 'eex/latest' && this.channels.has(payload)) {
                    this.pendingMarkets.add(payload);
                }
            }
            this.flushLatest();
        };
        this.onReconnect = () => {
            if (this.channels.size) this.load();
        };
        this.onVisibility = () => {
            if (!document.hidden && this.channels.size) this.load();
        };
        this.bus.addEventListener('notification', this.onPrices);
        this.bus.addEventListener('connect', this.onReconnect);
        this.bus.addEventListener('reconnect', this.onReconnect);
        document.addEventListener('visibilitychange', this.onVisibility);
        onWillStart(async () => {
            await this.load();
            if (this.alive) this.timer = setInterval(() => this.tick(), 1000);
        });
        onWillDestroy(() => {
            this.alive = false;
            clearInterval(this.timer);
            this.bus.removeEventListener('notification', this.onPrices);
            this.bus.removeEventListener('connect', this.onReconnect);
            this.bus.removeEventListener('reconnect', this.onReconnect);
            document.removeEventListener('visibilitychange', this.onVisibility);
            for (const market of this.channels) this.bus.deleteChannel(this.channel(market));
            this.channels.clear();
        });
    }
    channel(id) { return `eex_market_data.market.${id}`; }
    syncChannels(marketIds) {
        const next = new Set(marketIds);
        for (const market of this.channels) {
            if (!next.has(market)) this.bus.deleteChannel(this.channel(market));
        }
        const added = [...next].filter(market => !this.channels.has(market));
        this.channels = next;
        for (const market of added) {
            this.bus.addChannel(this.channel(market)).then(() => {
                if (!this.channels.has(market)) this.bus.deleteChannel(this.channel(market));
            }).catch(() => {
                // The periodic board check also works when WebSocket is unavailable.
            });
        }
    }
    scheduleNextCheck() {
        const seconds = this.state.data?.board_refresh_interval || 60;
        this.state.duration = seconds * 1000;
        this.state.nextAt = Date.now() + this.state.duration;
        this.nextChangeCheck = Date.now() + CHANGE_CHECK_MS;
    }
    tick() {
        const now = Date.now();
        // Only touch reactive state when a highlight actually expires.
        for (const [key, until] of Object.entries(this.state.changedCells)) {
            if (until <= now) delete this.state.changedCells[key];
        }
        if (document.hidden || !this.state.nextAt || this.state.busy) return;
        if (now >= this.state.nextAt) {
            this.load();
        } else if (now >= this.nextChangeCheck && this.selected) {
            this.checkForChanges();
        }
    }
    async checkForChanges() {
        this.nextChangeCheck = Date.now() + CHANGE_CHECK_MS;
        const watchlist = this.selected;
        try {
            const version = await this.orm.silent.call('eex.watchlist', 'dashboard_version', [watchlist]);
            if (this.alive && watchlist === this.requestedWatchlist && version !== this.version) {
                await this.load();
            }
        } catch {
            // The next full check reports connection problems.
        }
    }
    async load() {
        if (!this.alive) return;
        if (this.state.busy || this.deltaPending) {
            this.reloadQueued = true;
            return;
        }
        this.reloadQueued = false;
        const watchlist = this.requestedWatchlist;
        this.state.busy = true;
        try {
            const [data, version] = await Promise.all([
                this.orm.silent.call('eex.watchlist', 'dashboard_data', [watchlist]),
                watchlist ? this.orm.silent.call('eex.watchlist', 'dashboard_version', [watchlist]) : false,
            ]);
            if (this.alive && this.requestedWatchlist === watchlist) {
                this.version = data.selected === watchlist ? version : null;
                this.trackChanges(data);
                this.state.data = data;
                this.selected = data.selected;
                this.requestedWatchlist = data.selected;
                this.state.error = '';
                this.syncChannels(data.market_ids || []);
            }
        } catch (error) {
            if (this.alive && this.requestedWatchlist === watchlist) {
                this.state.error = 'Could not load the watchlist. Check your connection and access permissions.';
            }
        } finally {
            if (this.alive) {
                this.state.busy = false;
                this.scheduleNextCheck();
                this.runPending();
            }
        }
    }
    runPending() {
        if (this.reloadQueued) this.load();
        else this.flushLatest();
    }
    async flushLatest() {
        if (!this.alive || document.hidden || this.state.busy || this.deltaPending ||
                !this.pendingMarkets.size || this.requestedWatchlist !== this.selected) return;
        const markets = new Set([...this.pendingMarkets].filter(id => this.channels.has(id)));
        this.pendingMarkets.clear();
        if (!markets.size || !this.state.data) return;
        const watchlist = this.selected;
        this.deltaPending = true;
        try {
            const data = await this.orm.call('eex.watchlist', 'dashboard_latest', [watchlist, [...markets]]);
            if (!this.alive || this.requestedWatchlist !== watchlist) return;
            const rows = this.state.data.rows.filter(row => markets.has(row.market_id));
            const feeds = new Map((data?.rows || []).map(row => [row.id, row.feed]));
            if (rows.some(row => !feeds.has(row.instrument_id))) {
                this.reloadQueued = true;
                return;
            }
            const expires = Date.now() + 30000;
            const columns = this.state.data.columns.filter(column => column.source === 'stat' && column.type === 'number');
            for (const row of rows) {
                const feed = feeds.get(row.instrument_id);
                for (const column of columns) {
                    if ((row.feeds.stat.values[column.field] ?? null) !== (feed.values[column.field] ?? null)) {
                        this.state.changedCells[this.cellKey(row, column.key)] = expires;
                    }
                }
                row.feeds.stat = feed;
            }
        } catch (error) {
            // The next full cache check reconciles permissions, connectivity and any missed events.
        } finally {
            this.deltaPending = false;
            if (this.alive) this.runPending();
        }
    }
    get lastStatsAt() {
        let latest = '';
        for (const row of this.state.data.rows) {
            const fetched = row.feeds.stat.fetched_at;
            if (fetched && fetched > latest) latest = fetched;
        }
        return latest ? latest + ' UTC' : '—';
    }
    cellKey(row, key) { return `${row.id}:${key}`; }
    feedForColumn(row, column) {
        return ['instrument', 'calc'].includes(column.source) ? null : row.feeds[column.source];
    }
    rawValue(row, column) {
        let value;
        if (column.source === 'instrument') value = row[column.field];
        else if (column.source === 'calc') value = (row.calc || {})[column.field];
        else {
            const feed = row.feeds[column.source];
            value = column.type === 'number' || column.field in feed.values ? feed.values[column.field] : feed[column.field];
        }
        return value === undefined ? null : value;
    }
    get displayRows() {
        const items = [];
        let current = null;
        for (const row of this.state.data.rows) {
            if (this.state.data.group_by !== 'none' && row.group !== current) {
                current = row.group;
                items.push({ type: 'group', key: 'g:' + current, label: current,
                    count: this.state.data.rows.filter(item => item.group === current).length });
            }
            if (!this.state.collapsed[row.group]) items.push({ type: 'row', key: row.id, row });
        }
        return items;
    }
    toggleGroup(label) { this.state.collapsed[label] = !this.state.collapsed[label]; }
    trackChanges(data) {
        const current = this.state.data;
        if (current?.selected !== data.selected) {
            this.state.changedCells = {};
            return;
        }
        const byId = new Map(current.rows.map(row => [row.id, row]));
        const numeric = column => ['number', 'percent'].includes(column.type);
        const existing = new Set(current.columns.filter(numeric).map(column => column.key));
        const columns = data.columns.filter(column => numeric(column) && existing.has(column.key));
        const expires = Date.now() + 30000;
        for (const row of data.rows) {
            const previous = byId.get(row.id);
            if (!previous) continue;
            for (const column of columns) {
                if (this.rawValue(previous, column) !== this.rawValue(row, column)) {
                    this.state.changedCells[this.cellKey(row, column.key)] = expires;
                }
            }
        }
    }
    isChanged(row, key) { return Boolean(this.state.changedCells[this.cellKey(row, key)]); }
    async select(event) { this.requestedWatchlist = Number(event.target.value); await this.load(); }
    async refresh() {
        try {
            await this.orm.call('eex.watchlist', 'action_refresh', [[this.selected]]);
            this.notification.add('Refresh queued. The background worker starts collecting now, within the configured limits.', { type: 'info' });
            await this.load();
        } catch (error) {
            this.notification.add('Could not queue a refresh.', { type: 'danger' });
        }
    }
    edit() {
        return this.action.doAction({ type: 'ir.actions.act_window', res_model: 'eex.watchlist',
            res_id: this.selected, views: [[false, 'form']], target: 'current' });
    }
    create() {
        return this.action.doAction({ type: 'ir.actions.act_window', res_model: 'eex.watchlist',
            views: [[false, 'form']], target: 'current' });
    }
    importBook() {
        return this.action.doAction('eex_market_data.action_book_import');
    }
    async history() {
        const action = await this.orm.call('eex.watchlist', 'action_history', [[this.selected]]);
        return this.action.doAction(action);
    }
    async loadHistory() {
        const result = await this.orm.call('eex.watchlist', 'action_history_refresh', [[this.selected]]);
        this.notification.add(result.params.message, { type: result.params.type });
    }
    export() { window.location.assign(`/eex/watchlist/${this.selected}/export`); }
    exportBook() { window.location.assign(`/eex/watchlist/${this.selected}/book/export`); }
    exportHistory() { window.location.assign(`/eex/watchlist/${this.selected}/history/export`); }
    value(row, column) {
        const value = this.rawValue(row, column);
        if (value === null || value === '' || value === false && column.type !== 'availability') return '—';
        if (column.type === 'number') return (VOLUME_FIELDS.has(column.field) ? volumeFormatter : priceFormatter).format(value);
        if (column.type === 'percent') return percentFormatter.format(value) + ' %';
        if (column.type === 'time') return value + ' UTC';
        if (column.type === 'status') return this.label(value);
        if (column.type === 'availability') return value ? 'Available' : 'Outside latest catalogue';
        if (column.type === 'datetime') return value.length > 10 ? value + ' UTC' : value;
        return value;
    }
    label(status) {
        return { ok: 'Available', waiting: 'Awaiting data', empty: 'No data', stale: 'Stale cache',
            previous_day: 'Earlier trading day', error: 'Collection error', authentication: 'Authentication failed', disabled: 'Feed disabled', paused: 'Collection paused' }[status] || status;
    }
    shortTime(feed) { return feed.fetched_at ? feed.fetched_at.slice(11, 19) : '—'; }
    cellClass(row, column) {
        const feed = this.feedForColumn(row, column);
        const value = this.rawValue(row, column);
        return [['number', 'percent'].includes(column.type) ? 'text-end eex-number' : '',
            ['net_change', 'percent_change'].includes(column.key) && value > 0 ? 'eex-up' : '',
            ['net_change', 'percent_change'].includes(column.key) && value < 0 ? 'eex-down' : '',
            ['date', 'datetime', 'time'].includes(column.type) ? 'eex-time-cell' : '',
            column.type === 'text' ? 'eex-text-cell' : '',
            feed && ['stale', 'error', 'authentication', 'paused'].includes(feed.status) ? 'text-warning' : '',
        ].filter(Boolean).join(' ');
    }
    title(row, column) {
        const feed = this.feedForColumn(row, column);
        const value = this.rawValue(row, column);
        if (!feed) return value === null || value === '' ? '' : String(value);
        const detail = this.detail(feed);
        return column.key === 'last' && value === null && ['ok', 'empty'].includes(feed.status)
            ? 'No Last trade reported for this session.\n' + detail : detail;
    }
    detail(feed) {
        return `${this.label(feed.status)}\nTrading date: ${feed.trade_date || '—'}\nSource: ${feed.source_at ? feed.source_at + ' UTC' : 'Not supplied'}\nFetched: ${feed.fetched_at ? feed.fetched_at + ' UTC' : '—'}${feed.message ? '\n' + feed.message : ''}`;
    }
}
EexDashboard.template = 'eex_market_data.Dashboard';
EexDashboard.components = { EexCheckTimer };
registry.category('actions').add('eex_market_data.dashboard', EexDashboard);

export class EexHistoryDashboard extends Component {
    setup() {
        this.orm = useService('orm');
        this.action = useService('action');
        this.notification = useService('notification');
        this.watchlistId = this.props.action.params?.watchlist_id;
        this.state = useState({ data: null, error: '', busy: false, metric: 'settlement' });
        onWillStart(() => this.load());
    }
    async load(metric = this.state.metric) {
        if (this.state.busy) return;
        this.state.busy = true;
        try {
            const data = await this.orm.call(
                'eex.watchlist', 'history_dashboard_data', [this.watchlistId, metric]
            );
            this.state.data = data;
            this.state.metric = data.metric;
            this.state.error = '';
        } catch (error) {
            this.state.error = 'Could not load daily history. Check your connection and access permissions.';
        } finally {
            this.state.busy = false;
        }
    }
    selectMetric(event) { return this.load(event.target.value); }
    back() {
        return this.action.doAction({
            type: 'ir.actions.client', tag: 'eex_market_data.dashboard',
            params: { watchlist_id: this.watchlistId },
        });
    }
    async details() {
        const action = await this.orm.call('eex.watchlist', 'action_history_details', [[this.watchlistId], this.state.metric]);
        return this.action.doAction(action);
    }
    async loadHistory() {
        const result = await this.orm.call('eex.watchlist', 'action_history_refresh', [[this.watchlistId]]);
        this.notification.add(result.params.message, { type: result.params.type });
    }
    exportHistory() {
        window.location.assign(`/eex/watchlist/${this.watchlistId}/history/export`);
    }
    value(value, metric) {
        if (value === null || value === undefined) return '—';
        return new Intl.NumberFormat(undefined, {
            maximumFractionDigits: metric === 'volume' ? 2 : 4,
        }).format(value);
    }
}
EexHistoryDashboard.template = 'eex_market_data.HistoryDashboard';
registry.category('actions').add('eex_market_data.history_dashboard', EexHistoryDashboard);
