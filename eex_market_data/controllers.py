import io
from datetime import datetime

import pytz
import xlsxwriter
from werkzeug.exceptions import NotFound

from odoo import fields, http
from odoo.http import request, content_disposition

from .models.watchlist import VOLUME_FIELDS


class EexExport(http.Controller):
    def _watchlist(self, watchlist_id):
        watchlist = request.env['eex.watchlist'].browse(watchlist_id).exists()
        if not watchlist:
            raise NotFound()
        watchlist._check_read()
        return watchlist

    @staticmethod
    def _today():
        return datetime.now(pytz.timezone('Europe/Berlin')).date().isoformat()

    @http.route('/eex/watchlist/<int:watchlist_id>/export', type='http', auth='user', methods=['GET'])
    def export_watchlist(self, watchlist_id):
        """EEX_Live_<date>.xlsx: ALL INSTRUMENT in board order, BY INSTRUMENT grouped by
        label or contract type with one row per market."""
        watchlist = self._watchlist(watchlist_id)
        data = watchlist.dashboard_data(watchlist_id)
        output = io.BytesIO()
        book = xlsxwriter.Workbook(output, {'in_memory': True, 'strings_to_formulas': False, 'strings_to_urls': False})
        header = book.add_format({'bold': True, 'bg_color': '#173B49', 'font_color': '#FFFFFF'})
        group_format = book.add_format({'bold': True, 'bg_color': '#E8F0F2', 'font_color': '#173B49'})
        formats = {
            'number': book.add_format({'num_format': '#,##0.0000;[Red]-#,##0.0000'}),
            'volume': book.add_format({'num_format': '#,##0.##;[Red]-#,##0.##'}),
            'percent': book.add_format({'num_format': '0.00"%";[Red]-0.00"%"'}),
        }
        columns = data['columns']
        rows_by_id = {row['id']: row for row in data['rows']}

        def write_sheet(name, groups, group_title):
            sheet = book.add_worksheet(name)
            headers = ([group_title] if group_title else []) + [column['label'] for column in columns]
            sheet.write_row(0, 0, headers, header)
            offset = 1 if group_title else 0
            index = 0
            for group, rows in groups:
                for row in rows:
                    index += 1
                    if group_title:
                        sheet.write(index, 0, group or '', group_format)
                    for column_index, column in enumerate(columns, offset):
                        value = self._board_value(row, column)
                        if value is None:
                            continue
                        if column['type'] in ('number', 'percent'):
                            kind = 'percent' if column['type'] == 'percent' else \
                                'volume' if column['field'] in VOLUME_FIELDS else 'number'
                            sheet.write_number(index, column_index, value, formats[kind])
                        else:
                            sheet.write(index, column_index, value)
            sheet.freeze_panes(1, offset + 1)
            sheet.autofilter(0, 0, max(1, index), len(headers) - 1)
            sheet.set_column(0, max(0, len(headers) - 1), 18)

        grouped = data.get('group_by') not in (None, 'none')
        board = []
        for row in data['rows']:
            if board and board[-1][0] == row.get('group'):
                board[-1][1].append(row)
            else:
                board.append((row.get('group'), [row]))
        write_sheet('ALL INSTRUMENT', board, 'Market' if data.get('group_by') == 'market'
                    else 'Instrument' if grouped else None)
        lines = [line for line in watchlist._board_lines('live') if line['instrument']]
        by_instrument = [(name, [rows_by_id[line['key']] for line in group_lines if line['key'] in rows_by_id])
                         for name, group_lines in watchlist._group_lines(lines, 'category')]
        write_sheet('BY INSTRUMENT', by_instrument, 'Instrument')
        note = book.add_worksheet('About')
        note.set_column(0, 0, 105)
        for index, line in enumerate([
            'EEX watchlist: ' + data['name'],
            'Exported cached observations. Exporting does not fetch fresh market data.',
            'Subscription timing: ' + data['timing'],
            'ALL INSTRUMENT follows the board order; BY INSTRUMENT groups rows by label, or by contract type '
            'where a row has no label, with one row per market.',
            'Blank price cells mean unavailable data. Zero and negative prices are preserved.',
            'Bid, ask, trade and MRV dates and times are UTC. Prev. values are the latest stored daily '
            'history before the trading date; Hist. Volume sums the board\'s history window.',
            'Settlement is for the displayed trading date; no previous-day settlement is substituted.',
            'Check each feed status, trading date and fetch time before using its values.',
        ]):
            note.write_string(index, 0, line)
        book.close()
        return self._response(output, 'EEX_Live_%s.xlsx' % self._today())

    @http.route('/eex/watchlist/<int:watchlist_id>/book/export', type='http', auth='user', methods=['GET'])
    def export_book(self, watchlist_id):
        watchlist = self._watchlist(watchlist_id)
        source = watchlist.sudo()._source_yaml_current()
        payload = (source or watchlist._book_yaml()).encode('utf-8')
        filename = 'files.yaml' if source else 'eex-book-%s.yaml' % watchlist.id
        return request.make_response(payload, headers=[
            ('Content-Type', 'application/yaml; charset=utf-8'),
            ('Content-Disposition', content_disposition(filename)),
            ('Cache-Control', 'no-store'),
        ])

    @staticmethod
    def _board_value(row, column):
        if column['source'] == 'instrument':
            value = row.get(column['field'])
        elif column['source'] == 'calc':
            value = (row.get('calc') or {}).get(column['field'])
        else:
            feed = row['feeds'][column['source']]
            values = feed.get('values') or {}
            value = values.get(column['field']) if column['type'] == 'number' or column['field'] in values \
                else feed.get(column['field'])
        if column['type'] == 'status':
            return {'ok': 'Available', 'waiting': 'Awaiting data', 'empty': 'No data',
                    'stale': 'Stale cache', 'previous_day': 'Earlier trading day',
                    'error': 'Collection error', 'authentication': 'Authentication failed', 'disabled': 'Feed disabled',
                    'paused': 'Collection paused'}.get(value, value or '')
        if column['type'] == 'availability':
            return 'Available' if value else 'Outside latest catalogue'
        if column['type'] in ('datetime', 'time') and value:
            return value + ' UTC' if len(value) > 10 or column['type'] == 'time' else value
        return value if value not in (None, '') else None

    @http.route('/eex/watchlist/<int:watchlist_id>/history/export', type='http', auth='user', methods=['GET'])
    def export_history(self, watchlist_id):
        """EEX_Settlement_<date>.xlsx: one tab per market (or per category), dates down,
        one column per history line; rolling columns follow their contract by date."""
        watchlist = self._watchlist(watchlist_id)
        days = watchlist._history_window_days()
        tables = watchlist._history_tables('settlement', days)
        output = io.BytesIO()
        book = xlsxwriter.Workbook(output, {'in_memory': True, 'strings_to_formulas': False, 'strings_to_urls': False})
        title = book.add_format({'bold': True, 'font_size': 14, 'font_color': '#173B49'})
        header = book.add_format({'bold': True, 'bg_color': '#173B49', 'font_color': '#FFFFFF', 'text_wrap': True})
        subheader = book.add_format({'bold': True, 'bg_color': '#E8F0F2', 'font_color': '#173B49'})
        date_format = book.add_format({'num_format': 'yyyy-mm-dd'})
        timestamp_format = book.add_format({'num_format': 'yyyy-mm-dd hh:mm:ss'})
        price = book.add_format({'num_format': '#,##0.0000;[Red]-#,##0.0000'})
        used_names = {'History data', 'About'}
        instrument_ids, dates = set(), set()
        for table in tables:
            instrument_ids.update(table['instrument_ids'])
            dates.update(table['dates'])
            sheet = book.add_worksheet(self._sheet_name(table['name'], used_names))
            sheet.write(0, 0, '%s — settlement close' % table['name'], title)
            sheet.write(1, 0, 'Date', header)
            sheet.write(2, 0, '', subheader)
            for column, item in enumerate(table['instruments'], 1):
                heading = item['label'] or item['symbol'] or item['name']
                if table['by_category']:
                    heading = '%s %s' % (item['area'], heading)
                sheet.write(1, column, heading, header)
                sheet.write(2, column, item['name'], subheader)
            for index, row in enumerate(table['rows'], 3):
                sheet.write_datetime(index, 0, fields.Date.to_date(row['date']), date_format)
                for column, value in enumerate(row['values'], 1):
                    if value is not None:
                        sheet.write_number(index, column, value, price)
            sheet.freeze_panes(3, 1)
            sheet.set_column(0, 0, 13)
            sheet.set_column(1, max(1, len(table['instruments'])), 22)
        details = request.env['eex.historical'].search([
            ('instrument_id', 'in', sorted(instrument_ids)), ('trade_date', 'in', sorted(dates))],
            order='trade_date, instrument_id, metric') if instrument_ids and dates else []
        detail = book.add_worksheet('History data')
        detail_columns = ['Date', 'Market', 'Instrument', 'Short code', 'Maturity', 'Metric', 'Value',
                          'Currency', 'Unit', 'Source time (UTC)', 'Fetched (UTC)']
        detail.write_row(0, 0, detail_columns, header)
        detail_row = 1
        for row in details:
            unit = row.volume_unit if row.metric == 'volume' else row.price_unit
            detail.write_datetime(detail_row, 0, row.trade_date, date_format)
            detail.write_row(detail_row, 1, [row.market_id.name, row.instrument_id.name,
                row.instrument_id.short_code, row.instrument_id.maturity, row.metric])
            detail.write_number(detail_row, 6, row.value, price)
            detail.write_row(detail_row, 7, [row.currency or '', unit or ''])
            if row.source_at:
                detail.write_datetime(detail_row, 9, row.source_at, timestamp_format)
            if row.fetched_at:
                detail.write_datetime(detail_row, 10, row.fetched_at, timestamp_format)
            detail_row += 1
        detail.freeze_panes(1, 2)
        detail.autofilter(0, 0, max(1, detail_row - 1), len(detail_columns) - 1)
        detail.set_column(0, 0, 13)
        detail.set_column(1, 4, 24)
        detail.set_column(5, 8, 14)
        detail.set_column(9, 10, 22)
        about = book.add_worksheet('About')
        about.set_column(0, 0, 105)
        for index, line in enumerate([
            'EEX API daily history: ' + watchlist.name,
            'Dates run down each sheet; each column is one board line. A rolling line (for example '
            '/E.DB_DAILY<0>) shows, on each date, the contract it stood for on that date.',
            'Row 3 names the contract the line stands for today.',
            'Settlement close uses the EEX /sprs settlement price. Last trade from /stats is listed separately in the detail sheet.',
            'The detail sheet includes every stored metric returned by enabled historical feeds.',
            'This export uses the latest %s stored trading days per market and does not call EEX.' % days,
            'Blank cells mean EEX returned no value for that contract and date.',
        ]):
            about.write_string(index, 0, line)
        book.close()
        return self._response(output, 'EEX_Settlement_%s.xlsx' % self._today())

    @staticmethod
    def _sheet_name(name, used):
        base = ''.join('_' if char in '[]:*?/\\' else char for char in name)[:31] or 'Market'
        candidate = base
        suffix = 2
        while candidate in used:
            tail = ' %s' % suffix
            candidate = base[:31 - len(tail)] + tail
            suffix += 1
        used.add(candidate)
        return candidate

    @staticmethod
    def _response(output, filename):
        return request.make_response(output.getvalue(), headers=[
            ('Content-Type', 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'),
            ('Content-Disposition', content_disposition(filename)),
            ('Cache-Control', 'no-store'),
        ])
