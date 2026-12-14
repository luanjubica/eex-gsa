import hashlib
import json
import re
from datetime import datetime, timedelta

import pytz

from odoo import api, fields, models, _
from odoo.exceptions import AccessError, ValidationError

from ..services.client import INVALID_TOKEN_MESSAGE, MISSING_TOKEN_MESSAGE
from .market import CONTINUOUS_SYMBOLS, split_offset

INSTRUMENT_COLUMNS = [
    ('label', 'Label', 'instrument', 'label', 'text'),
    ('symbol', 'Symbol', 'instrument', 'symbol', 'text'),
    ('name', 'Instrument', 'instrument', 'name', 'text'),
    ('long_name', 'Description', 'instrument', 'long_name', 'text'),
    ('short_code', 'Short code', 'instrument', 'short_code', 'text'),
    ('isin', 'ISIN', 'instrument', 'isin', 'text'),
    ('market', 'Market', 'instrument', 'market', 'text'),
    ('commodity', 'Commodity', 'instrument', 'commodity', 'text'),
    ('area', 'Area', 'instrument', 'area', 'text'),
    ('maturity', 'Maturity', 'instrument', 'maturity', 'text'),
    ('maturity_type', 'Maturity type', 'instrument', 'maturity_type', 'text'),
    ('delivery_start', 'Delivery start', 'instrument', 'delivery_start', 'date'),
    ('delivery_end', 'Delivery end', 'instrument', 'delivery_end', 'date'),
    ('expiry_date', 'Expiry date', 'instrument', 'expiry_date', 'date'),
    ('currency', 'Currency', 'instrument', 'currency', 'text'),
    ('price_unit', 'Price unit', 'instrument', 'price_unit', 'text'),
    ('volume_unit', 'Volume unit', 'instrument', 'volume_unit', 'text'),
    ('available', 'Catalogue status', 'instrument', 'available', 'availability'),
    ('reference_date', 'Catalogue date', 'instrument', 'reference_date', 'date'),
]
METRIC_COLUMNS = [
    ('last', 'Last', 'stat', 'last', 'number'),
    ('bid', 'Bid', 'tob', 'bid', 'number'),
    ('ask', 'Ask', 'tob', 'ask', 'number'),
    ('settlement', 'Settlement', 'spr', 'settlement', 'number'),
    ('volume', 'Volume', 'stat', 'volume', 'number'),
    ('open', 'Open', 'stat', 'open', 'number'),
    ('high', 'High', 'stat', 'high', 'number'),
    ('low', 'Low', 'stat', 'low', 'number'),
]
# Sizes and open interest come from the same EEX rows as the prices; the rest
# is worked out from feed timestamps, the contract and stored daily history.
DETAIL_COLUMNS = [
    ('bid_size', 'Bid Size', 'tob', 'bid_size', 'number'),
    ('bid_date', 'Bid Date', 'calc', 'bid_date', 'date'),
    ('bid_time', 'Bid Time', 'calc', 'bid_time', 'time'),
    ('ask_size', 'Ask Size', 'tob', 'ask_size', 'number'),
    ('ask_date', 'Ask Date', 'calc', 'ask_date', 'date'),
    ('ask_time', 'Ask Time', 'calc', 'ask_time', 'time'),
    ('trade_size', 'Trade Size', 'stat', 'trade_size', 'number'),
    ('trade_date', 'Trade Date', 'calc', 'trade_date', 'date'),
    ('trade_time', 'Trade Time', 'calc', 'trade_time', 'time'),
    ('open_interest', 'Open Interest', 'stat', 'open_interest', 'number'),
    ('lot_size', 'Lot Size', 'tob', 'lot_size', 'number'),
    ('close_date', 'Close Date', 'calc', 'close_date', 'date'),
    ('mrv', 'Most Recent Value', 'calc', 'mrv', 'number'),
    ('mrv_at', 'MRV Date/Time', 'calc', 'mrv_at', 'datetime'),
    ('net_change', 'Net Change', 'calc', 'net_change', 'number'),
    ('percent_change', 'Percent Change', 'calc', 'percent_change', 'percent'),
    ('prev_close', 'Prev. Close', 'calc', 'prev_close', 'number'),
    ('prev_open', 'Prev. Open', 'calc', 'prev_open', 'number'),
    ('prev_high', 'Prev. High', 'calc', 'prev_high', 'number'),
    ('prev_low', 'Prev. Low', 'calc', 'prev_low', 'number'),
    ('prev_volume', 'Prev. Volume', 'calc', 'prev_volume', 'number'),
    ('hist_volume', 'Hist. Volume', 'calc', 'hist_volume', 'number'),
    ('contract_date', 'Contract Date', 'calc', 'contract_date', 'text'),
    ('display_date', 'Display Date', 'calc', 'display_date', 'text'),
]
FEED_COLUMNS = [
    ('stat_status', 'Statistics status', 'stat', 'status', 'status'),
    ('stat_trade_date', 'Statistics trading date', 'stat', 'trade_date', 'date'),
    ('stat_source_at', 'Statistics source (UTC)', 'stat', 'source_at', 'datetime'),
    ('stat_fetched_at', 'Statistics fetched (UTC)', 'stat', 'fetched_at', 'datetime'),
    ('tob_status', 'Bid / ask status', 'tob', 'status', 'status'),
    ('tob_trade_date', 'Bid / ask trading date', 'tob', 'trade_date', 'date'),
    ('tob_source_at', 'Bid / ask source (UTC)', 'tob', 'source_at', 'datetime'),
    ('tob_fetched_at', 'Bid / ask fetched (UTC)', 'tob', 'fetched_at', 'datetime'),
    ('spr_status', 'Settlement status', 'spr', 'status', 'status'),
    ('spr_trade_date', 'Settlement trading date', 'spr', 'trade_date', 'date'),
    ('spr_source_at', 'Settlement source (UTC)', 'spr', 'source_at', 'datetime'),
    ('spr_fetched_at', 'Settlement fetched (UTC)', 'spr', 'fetched_at', 'datetime'),
]
BOARD_COLUMNS = INSTRUMENT_COLUMNS + METRIC_COLUMNS + DETAIL_COLUMNS + FEED_COLUMNS
VOLUME_FIELDS = {'volume', 'prev_volume', 'hist_volume', 'bid_size', 'ask_size', 'trade_size',
                 'open_interest', 'lot_size'}
GROUP_BY = [('none', 'None'), ('market', 'Market'), ('category', 'Instrument category')]
MATURITY_ORDER = ['Day', 'Weekend', 'Week', 'Month', 'Quarter', 'Season', 'Year']
MONTH_NAMES = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']
BOARD_COLUMN_FIELDS = ['show_' + column[0] for column in BOARD_COLUMNS]
HISTORY_METRICS = [('settlement', 'Settlement close'), ('last', 'Last trade'), ('open', 'Open'),
                   ('high', 'High'), ('low', 'Low'), ('volume', 'Volume')]
BOOK_MONTH_CODES = {1: 'F', 2: 'G', 3: 'H', 4: 'J', 5: 'K', 6: 'M',
                    7: 'N', 8: 'Q', 9: 'U', 10: 'V', 11: 'X', 12: 'Z'}


class EexWatchlist(models.Model):
    _name = 'eex.watchlist'
    _description = 'EEX Personal Watchlist'
    _order = 'name, id'
    _check_company_auto = True

    name = fields.Char(required=True, default='My futures')
    active = fields.Boolean(default=True)
    owner_id = fields.Many2one('res.users', required=True, default=lambda self: self.env.user, ondelete='cascade')
    company_id = fields.Many2one('res.company', required=True, default=lambda self: self.env.company)
    shared = fields.Boolean(string='Share with EEX users in this company', default=False)
    instrument_ids = fields.Many2many('eex.instrument', string='Instruments', check_company=True)
    series_ids = fields.One2many('eex.watchlist.series', 'watchlist_id', string='Rolling contracts',
                                 check_company=True, copy=True)
    refresh_interval = fields.Integer(default=300, string='Collection interval (seconds; 0 = manual)')
    group_by = fields.Selection(GROUP_BY, string='Group rows by', required=True, default='none',
                                help='Market: one block per market. Instrument category: one block per label '
                                     '(WEEK+1, Month +1 ...) or, without labels, per contract type '
                                     '(Week, Month, Quarter ...), with a row for each market.')
    history_days = fields.Integer(string='History trading days', default=0,
                                  help='Trading days in Daily history and its export. 0 uses the connection setting.')
    source_yaml = fields.Text(readonly=True, copy=False)
    source_signature = fields.Char(readonly=True, copy=False)
    refresh_requested = fields.Boolean(readonly=True, default=True, copy=False)
    last_scheduled = fields.Datetime(readonly=True, copy=False)
    show_label = fields.Boolean(string='Label', default=True)
    show_symbol = fields.Boolean(string='Symbol')
    show_name = fields.Boolean(string='Instrument', default=True)
    show_long_name = fields.Boolean(string='Description', default=True)
    show_short_code = fields.Boolean(string='Short code')
    show_isin = fields.Boolean(string='ISIN')
    show_market = fields.Boolean(string='Market', default=True)
    show_commodity = fields.Boolean(string='Commodity')
    show_area = fields.Boolean(string='Area')
    show_maturity = fields.Boolean(string='Maturity', default=True)
    show_maturity_type = fields.Boolean(string='Maturity type')
    show_delivery_start = fields.Boolean(string='Delivery start', default=True)
    show_delivery_end = fields.Boolean(string='Delivery end', default=True)
    show_expiry_date = fields.Boolean(string='Expiry date')
    show_currency = fields.Boolean(string='Currency', default=True)
    show_price_unit = fields.Boolean(string='Price unit', default=True)
    show_volume_unit = fields.Boolean(string='Volume unit', default=True)
    show_available = fields.Boolean(string='Catalogue status')
    show_reference_date = fields.Boolean(string='Catalogue date')
    show_last = fields.Boolean(string='Last', default=True)
    show_bid = fields.Boolean(string='Bid', default=True)
    show_ask = fields.Boolean(string='Ask', default=True)
    show_settlement = fields.Boolean(string='Settlement', default=True)
    show_volume = fields.Boolean(string='Volume', default=True)
    show_open = fields.Boolean(string='Open', default=False)
    show_high = fields.Boolean(string='High', default=False)
    show_low = fields.Boolean(string='Low', default=False)
    show_bid_size = fields.Boolean(string='Bid Size')
    show_bid_date = fields.Boolean(string='Bid Date')
    show_bid_time = fields.Boolean(string='Bid Time')
    show_ask_size = fields.Boolean(string='Ask Size')
    show_ask_date = fields.Boolean(string='Ask Date')
    show_ask_time = fields.Boolean(string='Ask Time')
    show_trade_size = fields.Boolean(string='Trade Size')
    show_trade_date = fields.Boolean(string='Trade Date')
    show_trade_time = fields.Boolean(string='Trade Time')
    show_open_interest = fields.Boolean(string='Open Interest')
    show_lot_size = fields.Boolean(string='Lot Size')
    show_close_date = fields.Boolean(string='Close Date')
    show_mrv = fields.Boolean(string='Most Recent Value')
    show_mrv_at = fields.Boolean(string='MRV Date/Time')
    show_net_change = fields.Boolean(string='Net Change')
    show_percent_change = fields.Boolean(string='Percent Change')
    show_prev_close = fields.Boolean(string='Prev. Close')
    show_prev_open = fields.Boolean(string='Prev. Open')
    show_prev_high = fields.Boolean(string='Prev. High')
    show_prev_low = fields.Boolean(string='Prev. Low')
    show_prev_volume = fields.Boolean(string='Prev. Volume')
    show_hist_volume = fields.Boolean(string='Hist. Volume')
    show_contract_date = fields.Boolean(string='Contract Date')
    show_display_date = fields.Boolean(string='Display Date')
    show_stat_status = fields.Boolean(string='Statistics status', default=True)
    show_stat_trade_date = fields.Boolean(string='Statistics trading date')
    show_stat_source_at = fields.Boolean(string='Statistics source timestamp')
    show_stat_fetched_at = fields.Boolean(string='Statistics fetched timestamp', default=True)
    show_tob_status = fields.Boolean(string='Bid / ask status', default=True)
    show_tob_trade_date = fields.Boolean(string='Bid / ask trading date')
    show_tob_source_at = fields.Boolean(string='Bid / ask source timestamp')
    show_tob_fetched_at = fields.Boolean(string='Bid / ask fetched timestamp', default=True)
    show_spr_status = fields.Boolean(string='Settlement status', default=True)
    show_spr_trade_date = fields.Boolean(string='Settlement trading date')
    show_spr_source_at = fields.Boolean(string='Settlement source timestamp')
    show_spr_fetched_at = fields.Boolean(string='Settlement fetched timestamp', default=True)

    @api.constrains('refresh_interval', 'instrument_ids', 'series_ids', 'owner_id', 'company_id', 'history_days')
    def _validate_watchlist(self):
        for record in self:
            if record.refresh_interval != 0 and record.refresh_interval < 30:
                raise ValidationError(_('Use 0 for manual collection, or at least 30 seconds.'))
            if len(record.instrument_ids) + len(record.series_ids) > 500:
                raise ValidationError(_('A watchlist can contain at most 500 instruments.'))
            if record.company_id not in record.owner_id.company_ids:
                raise ValidationError(_('The owner must belong to the watchlist company.'))
            if not 0 <= record.history_days <= 366:
                raise ValidationError(_('History trading days must be between 0 and 366.'))

    @api.constrains(*BOARD_COLUMN_FIELDS)
    def _validate_board_columns(self):
        for record in self:
            if not any(record[field_name] for field_name in BOARD_COLUMN_FIELDS):
                raise ValidationError(_('Select at least one market board column.'))

    @api.model_create_multi
    def create(self, vals_list):
        if not self.env.su and not self.env.user.has_group('eex_market_data.group_eex_manager'):
            for vals in vals_list:
                if vals.get('owner_id', self.env.uid) != self.env.uid:
                    raise AccessError(_('You can only create your own watchlists.'))
                if vals.get('company_id', self.env.company.id) not in self.env.companies.ids:
                    raise AccessError(_('Select one of your allowed companies.'))
        return super().create(vals_list)

    def write(self, vals):
        if not self.env.su:
            if {'last_scheduled', 'refresh_requested'} & vals.keys():
                raise AccessError(_('Use the refresh action to request collection.'))
            if not self.env.user.has_group('eex_market_data.group_eex_manager'):
                if 'owner_id' in vals and vals['owner_id'] != self.env.uid:
                    raise AccessError(_('You cannot transfer ownership of a watchlist.'))
        if {'instrument_ids', 'series_ids'} & vals.keys():
            vals = dict(vals, refresh_requested=True)
        return super().write(vals)

    def _effective_instruments(self):
        return self.instrument_ids | self.series_ids.instrument_id

    def _watched_markets(self):
        return self.instrument_ids.market_id | self.series_ids.market_id

    # ----- Board lines: rows of the live board and columns of Daily history -----

    @staticmethod
    def _category(instrument, symbol=None):
        """Contract type of a line: Day, Week, Weekend, Month, Quarter, Season or Year."""
        maturity_type = ((instrument.maturity_type if instrument else '') or '').strip().lower()
        if not maturity_type and symbol:
            base = split_offset(symbol.strip().upper())[0]
            if base in CONTINUOUS_SYMBOLS:
                maturity_type = CONTINUOUS_SYMBOLS[base][1]
            else:
                maturity_type = {'M': 'month', 'Q': 'quarter', 'Y': 'year', 'S': 'season'}.get(base[-1:], '')
        for word, name in (('weekend', 'Weekend'), ('week', 'Week'), ('day', 'Day'), ('month', 'Month'),
                           ('quarter', 'Quarter'), ('season', 'Season'), ('year', 'Year')):
            if word in maturity_type:
                return name
        return (instrument.maturity_type if instrument else '') or 'Other'

    def _board_lines(self, role='live'):
        """Ordered lines for the live board (role 'live') or Daily history (role 'settlement').

        A rolling line keeps its own label even when another line shows the same
        contract; unlabeled lines and fixed instruments showing one contract are
        merged into one, as before labels existed.
        """
        self.ensure_one()
        today = fields.Date.today()
        allowed = ('live', 'both') if role == 'live' else ('settlement', 'both')
        lines = []
        for line in self.series_ids:
            if line.role in allowed:
                lines.append({'key': 's%s' % line.id, 'series': line, 'instrument': line.instrument_id,
                              'market': line.market_id, 'label': line.label or '', 'symbol': line.symbol,
                              'sequence': line.sequence})
        for instrument in self.instrument_ids:
            lines.append({'key': 'i%s' % instrument.id, 'series': False, 'instrument': instrument,
                          'market': instrument.market_id, 'label': '', 'symbol': '', 'sequence': 0})

        def order(line):
            instrument = line['instrument']
            return (line['sequence'], instrument.short_code or '', instrument.delivery_start or today,
                    instrument.maturity or '', line['key'][0] == 'i', line['key'])

        result, seen = [], set()
        for line in sorted(lines, key=order):
            instrument = line['instrument']
            if not line['label'] and instrument:
                if instrument.id in seen:
                    continue
                seen.add(instrument.id)
            line['category'] = line['label'] or self._category(instrument, line['symbol'])
            result.append(line)
        return result

    def _group_lines(self, lines, mode=None):
        """[(group name or False, lines)] in display order for a grouping mode."""
        mode = mode or self.group_by
        if not lines:
            return []
        if mode not in ('market', 'category'):
            return [(False, lines)]
        market_rank = {}
        for index, line in enumerate(lines):
            market = line['market']
            rank = market_rank.get(market.id)
            market_rank[market.id] = (min(rank[0], line['sequence']), market.name) if rank \
                else (line['sequence'], market.name)
        if mode == 'market':
            groups = {}
            for line in lines:
                groups.setdefault(line['market'].id, []).append(line)
            return [(lines_[0]['market'].name, lines_)
                    for _market, lines_ in sorted(groups.items(), key=lambda item: market_rank[item[0]])]
        groups, first = {}, {}
        for index, line in enumerate(lines):
            groups.setdefault(line['category'], []).append(line)
            first.setdefault(line['category'], (line['sequence'], index))
        # A label keeps its place in the file even where some market has no contract for it yet.
        for line in self.series_ids.sorted(lambda item: (item.sequence, item.id)):
            if line.label in first:
                first[line.label] = min(first[line.label], (line.sequence, -1))

        def category_rank(name):
            if name in MATURITY_ORDER and not any(line['label'] == name for line in groups[name]):
                return (1, MATURITY_ORDER.index(name), 0)
            return (0,) + first[name]

        positions = {line['key']: index for index, line in enumerate(lines)}
        return [(name, sorted(groups[name], key=lambda line: (market_rank[line['market'].id], positions[line['key']])))
                for name in sorted(groups, key=category_rank)]

    # ----- files.yaml round trip -----

    def _lines_signature(self):
        self.ensure_one()
        parts = sorted('%s|%s|%s|%s' % (line.market_id.id, line.symbol, line.role, line.label or '')
                       for line in self.series_ids)
        parts += sorted('i%s' % instrument_id for instrument_id in self.instrument_ids.ids)
        return hashlib.sha256('\n'.join(parts).encode()).hexdigest()

    def _remember_source(self, text):
        self.ensure_one()
        self.write({'source_yaml': text, 'source_signature': self._lines_signature()})

    def _source_yaml_current(self):
        """The imported files.yaml, while the board's lines still match it."""
        self.ensure_one()
        if self.source_yaml and self.source_signature == self._lines_signature():
            return self.source_yaml
        return False

    def _check_read(self):
        self.ensure_one()
        self.check_access_rights('read')
        self.check_access_rule('read')

    def action_refresh(self):
        self._check_read()
        self.sudo().write({'refresh_requested': True})
        self.env['eex.job']._trigger_collection()
        return {'type': 'ir.actions.client', 'tag': 'display_notification', 'params': {
            'title': _('Refresh queued'), 'message': _('Collection runs in the background, subject to the minimum interval.'),
            'type': 'success', 'sticky': False}}

    def action_dashboard(self):
        self._check_read()
        return {'type': 'ir.actions.client', 'tag': 'eex_market_data.dashboard', 'params': {'watchlist_id': self.id}}

    def action_export(self):
        self._check_read()
        return {'type': 'ir.actions.act_url', 'url': '/eex/watchlist/%s/export' % self.id, 'target': 'self'}

    def action_book_export(self):
        self._check_read()
        return {'type': 'ir.actions.act_url', 'url': '/eex/watchlist/%s/book/export' % self.id, 'target': 'self'}

    @staticmethod
    def _book_symbol(instrument):
        short_code = (instrument.short_code or '').strip().upper()
        if not re.fullmatch(r'[A-Z0-9_]+', short_code):
            raise ValidationError(_('Instrument %s has a short code that cannot be exported.') % instrument.name)
        maturity = (instrument.maturity or '').strip()
        match = re.fullmatch(r'(\d{4})(\d{2})', maturity)
        if not match or int(match.group(2)) not in BOOK_MONTH_CODES:
            raise ValidationError(_('Instrument %s has a maturity that cannot be exported.') % instrument.name)
        return '/E.%s%s%s' % (short_code, BOOK_MONTH_CODES[int(match.group(2))], match.group(1)[2:])

    def _book_yaml(self):
        self.ensure_one()
        connection = self.env['eex.connection'].sudo().search([('company_id', '=', self.company_id.id)], limit=1)
        instruments = self.instrument_ids.sorted(
            lambda instrument: (instrument.commodity, instrument.area, instrument.short_code,
                                instrument.delivery_start or fields.Date.today(), instrument.maturity))
        grouped = {}
        for instrument in instruments:
            grouped.setdefault(instrument.market_id, {}).setdefault(self._book_symbol(instrument), None)
        for series in self.series_ids:
            grouped.setdefault(series.market_id, {}).setdefault(series.symbol, None)
        markets = sorted(grouped, key=lambda market: (market.commodity, market.area))

        default_commodity = markets[0].commodity if markets else 'POWER'
        lines = [
            '# Generated from the Odoo EEX market board %s.' % json.dumps(self.name, ensure_ascii=False),
            '# Save this file as config/book.yaml for the eex-data tool.',
            'history_days: %s' % (connection.history_backfill_days if connection else 10),
            'history_keep_days: %s' % (connection.retention_days if connection else 90),
            'commodity: %s' % default_commodity,
            'market: derivatives',
            '',
        ]
        if not grouped:
            lines.append('sheets: []')
            return '\n'.join(lines) + '\n'

        lines.append('sheets:')
        for market in markets:
            lines.extend([
                '  - name: %s' % json.dumps(market.name, ensure_ascii=False),
                '    area: %s' % json.dumps(market.area, ensure_ascii=False),
            ])
            if market.commodity != default_commodity:
                lines.append('    commodity: %s' % json.dumps(market.commodity, ensure_ascii=False))
            lines.append('    instruments:')
            lines.extend('      - %s' % symbol for symbol in grouped[market])
            lines.append('')
        return '\n'.join(lines).rstrip() + '\n'

    def action_history(self):
        self._check_read()
        return {'type': 'ir.actions.client', 'tag': 'eex_market_data.history_dashboard',
                'params': {'watchlist_id': self.id}}

    def action_history_details(self, metric='settlement'):
        self._check_read()
        labels = dict(HISTORY_METRICS)
        metric = metric if metric in labels else 'settlement'
        return {'type': 'ir.actions.act_window', 'name': _('EEX daily history: %s') % labels[metric],
                'res_model': 'eex.historical', 'view_mode': 'graph,tree,pivot',
                'views': [(False, 'graph'), (False, 'tree'), (False, 'pivot')],
                'domain': [('instrument_id', 'in', self._effective_instruments().ids), ('metric', '=', metric)],
                'context': {'fill_temporal': False}}

    def action_history_refresh(self):
        self._check_read()
        markets = self._watched_markets().filtered('enabled')
        # Queue before touching market rows, like the collector, to preserve lock order.
        for market in markets:
            self.env['eex.job'].sudo()._enqueue(market.connection_id, 'dates', market)
        markets.sudo().write({'history_requested': True})
        self.env['eex.job']._trigger_collection()
        days = self._history_window_days()
        return {'type': 'ir.actions.client', 'tag': 'display_notification', 'params': {
            'title': _('History queued'),
            'message': _('The last %s available trading days will load in the background.') % days,
            'type': 'success', 'sticky': False}}

    def action_history_export(self):
        self._check_read()
        return {'type': 'ir.actions.act_url', 'url': '/eex/watchlist/%s/history/export' % self.id, 'target': 'self'}

    def _history_window_days(self, connection=None):
        self.ensure_one()
        if connection is None:
            connection = self.env['eex.connection'].sudo().search([('company_id', '=', self.company_id.id)], limit=1)
        return self.history_days or (connection.history_backfill_days if connection else 10)

    def _history_table(self, lines, days, metric):
        """Dates down, one column per line. A rolling line shows, for each date,
        the contract its symbol stood for on that date."""
        History = self.env['eex.historical']
        markets = self.env['eex.market'].browse(sorted({line['market'].id for line in lines}))
        groups = History.read_group([('market_id', 'in', markets.ids), ('metric', '=', metric)],
                                    ['trade_date'], ['trade_date:day'], limit=days, orderby='trade_date desc')
        dates = sorted(group['__range']['trade_date:day']['from'] for group in groups)
        resolvers = {}
        cells = []
        instrument_ids = set()
        for line in lines:
            column = []
            for trade_date in dates:
                if line['series']:
                    market = line['market']
                    if market.id not in resolvers:
                        resolvers[market.id] = market._history_resolver()
                    instrument = resolvers[market.id](line['symbol'], fields.Date.to_date(trade_date))
                else:
                    instrument = line['instrument']
                column.append(instrument.id or False)
                if instrument:
                    instrument_ids.add(instrument.id)
            cells.append(column)
        rows = History.search([('instrument_id', 'in', sorted(instrument_ids)), ('metric', '=', metric),
                               ('trade_date', 'in', dates)]) if dates and instrument_ids else History
        values = {(str(row.trade_date), row.instrument_id.id): row.value for row in rows}
        latest_fetch = max(rows.mapped('fetched_at'), default=False)
        columns = []
        for line in lines:
            instrument = line['instrument']
            columns.append({
                'id': line['key'], 'label': line['label'], 'symbol': line['symbol'],
                'market': line['market'].name, 'area': line['market'].area,
                'name': instrument.name if instrument else line['symbol'],
                'short_code': instrument.short_code or '', 'maturity': instrument.maturity or '',
                'currency': instrument.currency or '',
                'unit': (instrument.volume_unit if metric == 'volume' else instrument.price_unit) or '',
            })
        return {
            'instruments': columns,
            'rows': [{'date': str(trade_date),
                      'values': [values.get((trade_date, cells[index][position]))
                                 for index in range(len(lines))]}
                     for position, trade_date in enumerate(dates)],
            'instrument_ids': sorted(instrument_ids), 'dates': dates, 'latest_fetch': latest_fetch,
        }

    def _history_tables(self, metric, days):
        """Daily history tables: one per market, or one per instrument category
        (with a column per market) when the board groups by category."""
        self.ensure_one()
        lines = self._board_lines('settlement')
        mode = 'category' if self.group_by == 'category' else 'market'
        tables = []
        for index, (name, group_lines) in enumerate(self._group_lines(lines, mode)):
            table = self._history_table(group_lines, days, metric)
            table.update(id=index + 1, name=name or self.name, by_category=mode == 'category')
            tables.append(table)
        return tables

    @api.model
    def history_dashboard_data(self, watchlist_id, metric='settlement'):
        self.check_access_rights('read')
        watchlist = self.browse(int(watchlist_id)).exists()
        if not watchlist:
            return {'name': '', 'metric': metric, 'metrics': [], 'tables': [], 'days': 10, 'updated_at': False}
        watchlist._check_read()
        labels = dict(HISTORY_METRICS)
        if metric not in labels:
            metric = 'settlement'
        days = watchlist._history_window_days()
        tables = watchlist._history_tables(metric, days)
        latest_fetch = max([table['latest_fetch'] for table in tables if table['latest_fetch']], default=False)
        for table in tables:
            for key in ('instrument_ids', 'dates', 'latest_fetch'):
                table.pop(key)
        return {'name': watchlist.name, 'watchlist_id': watchlist.id, 'metric': metric,
                'metric_label': labels[metric], 'metrics': [{'key': key, 'label': label}
                                                            for key, label in HISTORY_METRICS],
                'tables': tables, 'days': days,
                'updated_at': fields.Datetime.to_string(latest_fetch) if latest_fetch else False}

    def _safe_book_symbol(self, instrument):
        try:
            return self._book_symbol(instrument)
        except ValidationError:
            return ''

    def _previous_sessions(self, instruments, days):
        """Per contract: the latest stored daily value of each metric before its
        market's trading date, plus the volume summed over the last `days` sessions."""
        result = {instrument.id: {} for instrument in instruments}
        if not instruments:
            return result
        today = fields.Date.today()
        cutoffs = {instrument.id: instrument.market_id.trade_date or today for instrument in instruments}
        since = min(cutoffs.values()) - timedelta(days=max(21, 2 * days + 14))
        rows = self.env['eex.historical'].search([
            ('instrument_id', 'in', instruments.ids), ('trade_date', '>=', since),
            ('trade_date', '<', max(cutoffs.values()))], order='trade_date desc')
        volumes = {}
        for row in rows:
            instrument_id = row.instrument_id.id
            if row.trade_date >= cutoffs[instrument_id]:
                continue
            data = result[instrument_id]
            data.setdefault(row.metric, row.value)
            if row.metric == 'settlement':
                data.setdefault('close_date', row.trade_date)
            if row.metric == 'volume':
                volumes.setdefault(instrument_id, {}).setdefault(row.trade_date, row.value)
        for instrument_id, by_date in volumes.items():
            result[instrument_id]['hist_volume'] = sum(value for _date, value in
                                                       sorted(by_date.items(), reverse=True)[:days])
        return result

    @classmethod
    def _contract_period(cls, instrument):
        start = instrument.delivery_start
        if not start:
            return instrument.maturity or ''
        category = cls._category(instrument)
        year = start.year % 100
        if category == 'Year':
            return 'Cal-%02d' % year
        if category == 'Quarter':
            return 'Q%s-%02d' % ((start.month - 1) // 3 + 1, year)
        if category == 'Season':
            return '%s-%02d' % ('Sum' if 4 <= start.month <= 9 else 'Win', year)
        if category == 'Month':
            return '%s-%02d' % (MONTH_NAMES[start.month - 1], year)
        if category == 'Week':
            iso_year, week, _day = start.isocalendar()
            return 'Wk%02d-%02d' % (week, iso_year % 100)
        if category == 'Weekend':
            return 'WkE %s' % start.strftime('%d.%m.%y')
        return start.strftime('%d.%m.%y')

    def _calc_values(self, instrument, feeds, previous):
        """Derived board columns: feed dates and times, previous session, change and MRV."""
        stat, tob, spr = feeds['stat'], feeds['tob'], feeds['spr']
        last = stat['values'].get('last')
        settlement = spr['values'].get('settlement')
        calc = {'contract_date': self._contract_period(instrument), 'display_date': instrument.name or ''}
        quoted_at = tob.get('source_at') or ''
        for side in ('bid', 'ask'):
            if tob['values'].get(side) is not None and quoted_at:
                calc[side + '_date'], calc[side + '_time'] = quoted_at[:10], quoted_at[11:19]
        trade_at = stat['values'].get('trade_at') or ''
        if last is not None:
            calc['trade_date'] = trade_at[:10] or stat.get('trade_date')
            calc['trade_time'] = trade_at[11:19] or None
        if settlement is not None:
            calc['close_date'] = spr.get('trade_date')
        prev_close = previous.get('settlement')
        calc.update(prev_close=prev_close, prev_open=previous.get('open'), prev_high=previous.get('high'),
                    prev_low=previous.get('low'), prev_volume=previous.get('volume'),
                    hist_volume=previous.get('hist_volume'))
        market_date = str(instrument.market_id.trade_date) if instrument.market_id.trade_date else None
        if last is not None and stat.get('trade_date') == market_date:
            mrv, mrv_at = last, trade_at or stat.get('source_at') or stat.get('fetched_at')
        elif settlement is not None:
            mrv, mrv_at = settlement, spr.get('source_at') or spr.get('trade_date')
        elif prev_close is not None:
            mrv, mrv_at = prev_close, str(previous['close_date'])
        else:
            mrv, mrv_at = None, None
        calc.update(mrv=mrv, mrv_at=mrv_at)
        if mrv is not None and prev_close is not None:
            calc['net_change'] = round(mrv - prev_close, 6)
            if prev_close:
                calc['percent_change'] = round(100 * (mrv - prev_close) / abs(prev_close), 4)
        return calc

    @staticmethod
    def _dashboard_feed(instrument, kind, connection, active_feeds, quote, job, now, today, stale_after):
        status = 'waiting'
        if not connection or not connection.enabled or not connection.active or not instrument.market_id.enabled:
            status = 'paused'
        elif kind not in active_feeds:
            status = 'disabled'
        elif job and job.message:
            status = 'authentication' if job.message in (MISSING_TOKEN_MESSAGE, INVALID_TOKEN_MESSAGE) else 'error'
        elif quote:
            status = 'empty' if quote.status == 'empty' else 'ok'
            if (now - quote.fetched_at).total_seconds() > stale_after:
                status = 'stale'
            elif quote.trade_date != today and status == 'ok':
                status = 'previous_day'
        return {
            'status': status,
            'values': dict(quote.values_json or {}, **(quote.details_json or {})) if quote else {},
            'trade_date': str(quote.trade_date) if quote else None,
            'source_at': fields.Datetime.to_string(quote.source_at) if quote and quote.source_at else None,
            'fetched_at': fields.Datetime.to_string(quote.fetched_at) if quote else None,
            'message': job.message if job else None,
        }

    def _stat_stale_after(self, connection, fast_last):
        return (max(30, 3 * connection.fast_last_interval) if fast_last
                else max(connection.stale_after, self.refresh_interval * 2) if connection else 60)

    @api.model
    def dashboard_latest(self, watchlist_id, market_ids):
        """Refresh only statistics for the requested markets on an accessible board."""
        watchlist = self.browse(int(watchlist_id)).exists()
        if not watchlist:
            return None
        watchlist._check_read()
        requested = set(int(market_id) for market_id in market_ids)
        instruments = watchlist._effective_instruments().filtered(
            lambda instrument: instrument.market_id.id in requested)
        markets = instruments.market_id
        connection = self.env['eex.connection'].sudo().search([('company_id', '=', watchlist.company_id.id)], limit=1)
        feeds = connection._feeds() if connection else []
        fast_last = connection and connection.fast_last and connection._uses_service_collector()
        fetched = self.env['eex.quote'].search([('instrument_id', 'in', instruments.ids), ('kind', '=', 'stat')])
        quotes = {quote.instrument_id.id: quote for quote in fetched}
        jobs = self.env['eex.job'].sudo().search([('market_id', 'in', markets.ids), ('kind', '=', 'stat')])
        by_market = {job.market_id.id: job for job in jobs}
        now = fields.Datetime.now()
        today = datetime.now(pytz.timezone('Europe/Berlin')).date()
        stale_after = watchlist._stat_stale_after(connection, fast_last)
        return {'rows': [
            {'id': instrument.id, 'market_id': instrument.market_id.id, 'feed': self._dashboard_feed(
                instrument, 'stat', connection, feeds, quotes.get(instrument.id),
                by_market.get(instrument.market_id.id), now, today, stale_after)}
            for instrument in instruments
        ]}

    @api.model
    def dashboard_version(self, watchlist_id):
        """Cheap fingerprint of everything the board shows; it changes whenever
        the board should reload. Polled every few seconds by open boards."""
        self.check_access_rights('read')
        watchlist = self.browse(int(watchlist_id)).exists()
        if not watchlist:
            return False
        watchlist._check_read()
        instruments = watchlist._effective_instruments()
        markets = watchlist._watched_markets().sudo()
        quote = self.env['eex.quote'].sudo().search(
            [('instrument_id', 'in', instruments.ids)], order='write_date desc', limit=1)
        job = self.env['eex.job'].sudo().search(
            [('market_id', 'in', markets.ids), ('kind', 'in', ['stat', 'tob', 'spr'])],
            order='write_date desc', limit=1)
        connection = self.env['eex.connection'].sudo().search(
            [('company_id', '=', watchlist.company_id.id)], limit=1)
        series = watchlist.series_ids.sorted('write_date', reverse=True)[:1]
        parts = [watchlist.write_date, quote.write_date, job.write_date, connection.write_date,
                 max(markets.mapped('write_date'), default=False), series.write_date,
                 ','.join(map(str, instruments.ids))]
        return '|'.join(str(part or '') for part in parts)

    @api.model
    def dashboard_data(self, watchlist_id=False):
        self.check_access_rights('read')
        lists = self.search([])
        watchlist = self.browse(int(watchlist_id)).exists() if watchlist_id else lists[:1]
        result = {'watchlists': [{'id': item.id, 'name': item.name} for item in lists],
                  'selected': False, 'rows': [], 'columns': []}
        if not watchlist:
            return result
        watchlist._check_read()
        connection = self.env['eex.connection'].sudo().search([('company_id', '=', watchlist.company_id.id)], limit=1)
        lines = [line for line in watchlist._board_lines('live') if line['instrument']]
        hidden = set()
        if not any(line['label'] for line in lines):
            hidden.add('label')
        columns = [{'key': key, 'label': label, 'source': source, 'field': field, 'type': value_type}
                   for key, label, source, field, value_type in BOARD_COLUMNS
                   if watchlist['show_' + key] and key not in hidden]
        if not columns:
            columns = [{'key': 'name', 'label': 'Instrument', 'source': 'instrument', 'field': 'name', 'type': 'text'}]
        instruments = watchlist._effective_instruments()
        markets = watchlist._watched_markets()
        service = connection and connection._uses_service_collector()
        fast_last = bool(service and connection.fast_last and connection.collect_stat)
        result.update(selected=watchlist.id, name=watchlist.name, columns=columns, group_by=watchlist.group_by,
                      live_stats=fast_last,
                      fast_last_interval=connection.fast_last_interval if fast_last else False,
                      market_ids=markets.ids if fast_last else [],
                      unresolved_series=watchlist.series_ids.filtered(lambda line: not line.instrument_id).mapped('symbol'),
                      refresh_interval=watchlist.refresh_interval,
                      minimum_refresh=connection.minimum_refresh if connection else 60,
                      board_refresh_interval=connection.board_refresh_interval if connection else 60,
                      timing=connection.data_timing if connection else 'unknown',
                      enabled=bool(connection and connection.enabled),
                      pending=watchlist.refresh_requested,
                      can_edit=watchlist.owner_id == self.env.user or self.env.user.has_group('eex_market_data.group_eex_manager'))
        now = fields.Datetime.now()
        today = datetime.now(pytz.timezone('Europe/Berlin')).date()
        jobs = self.env['eex.job'].sudo().search([
            ('market_id', 'in', markets.ids), ('kind', 'in', ['stat', 'tob', 'spr'])])
        jobs_by_key = {}
        for job in jobs:
            key = (job.market_id.id, job.kind)
            current = jobs_by_key.get(key)
            if not current or (job.last_attempt or datetime.min) > (current.last_attempt or datetime.min):
                jobs_by_key[key] = job
        enabled_markets = markets.filtered('enabled')
        feed_kinds = connection._feeds() if connection and connection.enabled and connection.active else []
        expected = [(market.id, kind) for market in enabled_markets for kind in feed_kinds]
        completed = failed = 0
        for key in expected:
            job = jobs_by_key.get(key)
            attempted = bool(job and watchlist.last_scheduled and job.last_attempt and
                             job.last_attempt >= watchlist.last_scheduled)
            if job and (attempted or job.state == 'failed') and job.state in ('done', 'failed'):
                completed += 1
                failed += int(job.state == 'failed')
        total = len(expected)
        if not connection or not connection.enabled or not connection.active:
            progress_status, progress_label = 'paused', _('Collection paused')
        elif watchlist.refresh_requested:
            progress_status, progress_label = 'queued', _('Queued for collection')
            completed = 0
        elif total and completed < total:
            progress_status = 'collecting'
            progress_label = _('Collecting %s of %s feeds') % (completed, total)
        elif failed:
            progress_status = 'error'
            progress_label = _('Complete with %s errors') % failed
        else:
            progress_status, progress_label = 'complete', _('Collection complete')
        result['collection_progress'] = {
            'status': progress_status, 'label': progress_label, 'done': completed, 'total': total,
            'percent': round(100 * completed / total) if total else 0,
            'last_scheduled': fields.Datetime.to_string(watchlist.last_scheduled)
                              if watchlist.last_scheduled else False,
        }
        quotes = {(quote.instrument_id.id, quote.kind): quote for quote in instruments.quote_ids}
        normal_stale = max(connection.stale_after, watchlist.refresh_interval * 2) if connection else 60
        fast_stale = watchlist._stat_stale_after(connection, fast_last)
        board_instruments = self.env['eex.instrument'].browse(sorted({line['instrument'].id for line in lines}))
        previous = watchlist._previous_sessions(board_instruments, watchlist._history_window_days(connection))
        feeds_by_instrument = {}
        for group, group_lines in watchlist._group_lines(lines):
            for line in group_lines:
                instrument = line['instrument']
                if instrument.id not in feeds_by_instrument:
                    feeds_by_instrument[instrument.id] = {
                        kind: self._dashboard_feed(instrument, kind, connection, feed_kinds,
                                                   quotes.get((instrument.id, kind)),
                                                   jobs_by_key.get((instrument.market_id.id, kind)), now, today,
                                                   fast_stale if kind == 'stat' else normal_stale)
                        for kind in ('stat', 'tob', 'spr')
                    }
                feeds = feeds_by_instrument[instrument.id]
                result['rows'].append({'id': line['key'], 'instrument_id': instrument.id, 'group': group or '',
                    'label': line['label'], 'symbol': line['symbol'] or watchlist._safe_book_symbol(instrument),
                    'name': instrument.name, 'long_name': instrument.long_name,
                    'short_code': instrument.short_code, 'isin': instrument.isin,
                    'market': instrument.market_id.name, 'market_id': instrument.market_id.id, 'commodity': instrument.commodity, 'area': instrument.area,
                    'maturity': instrument.maturity, 'maturity_type': instrument.maturity_type,
                    'currency': instrument.currency, 'price_unit': instrument.price_unit,
                    'volume_unit': instrument.volume_unit, 'available': instrument.available,
                    'delivery_start': str(instrument.delivery_start) if instrument.delivery_start else '',
                    'delivery_end': str(instrument.delivery_end) if instrument.delivery_end else '',
                    'expiry_date': str(instrument.expiry_date) if instrument.expiry_date else '',
                    'reference_date': str(instrument.reference_date) if instrument.reference_date else '',
                    'feeds': feeds,
                    'calc': watchlist._calc_values(instrument, feeds, previous.get(instrument.id, {}))})
        return result
