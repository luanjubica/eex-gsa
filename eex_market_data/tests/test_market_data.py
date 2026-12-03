import base64
import os
from datetime import datetime, timedelta

import pytz
from unittest.mock import patch
from unittest import TestCase

from odoo import fields
from odoo.exceptions import AccessError, ValidationError, UserError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase, new_test_user

from ..services.client import EexError


@tagged('post_install', '-at_install')
class TestEexMarketData(TransactionCase):
    def setUp(self):
        super().setUp()
        self.connection = self.env['eex.connection'].create({'name': 'Test EEX', 'enabled': True, 'collect_tob': True})
        self.market = self.env['eex.market'].create({'connection_id': self.connection.id, 'commodity': 'POWER',
                                                  'area': 'DE', 'enabled': True, 'trade_date': fields.Date.today()})
        self.instrument = self.env['eex.instrument'].create({'name': 'DEBM OCT26', 'market_id': self.market.id,
            'isin': 'DE000TEST001', 'short_code': 'DEBM', 'maturity': '202610', 'currency': 'EUR', 'price_unit': 'MWh'})
        self.alice = new_test_user(self.env, login='eex_alice', groups='eex_market_data.group_eex_user')
        self.bob = new_test_user(self.env, login='eex_bob', groups='eex_market_data.group_eex_user')
        self.watchlist = self.env['eex.watchlist'].with_user(self.alice).create({
            'name': 'Private', 'instrument_ids': [(6, 0, self.instrument.ids)]})

    def row(self, **values):
        return dict({'InstrumentISIN': self.instrument.isin, 'InstrumentType': 'Simple Instrument',
            'Cmdty': 'POWER', 'Area': 'DE', 'TrdDate': str(self.market.trade_date)}, **values)

    def job(self, kind='stat', history_from=None, history_to=None, repeat=True):
        return self.env['eex.job']._enqueue(self.connection, kind, self.market,
                                            instrument=self.instrument if kind.startswith('hist_') else None,
                                            history_from=history_from, history_to=history_to,
                                            repeat=repeat)

    def test_private_shared_and_read_only_access(self):
        other = self.watchlist.with_user(self.bob)
        with self.assertRaises(AccessError):
            other.read(['name'])
        with self.assertRaises(AccessError):
            other.dashboard_data(self.watchlist.id)
        with self.assertRaises(AccessError):
            other.action_refresh()
        self.watchlist.write({'shared': True})
        self.assertEqual(other.read(['name'])[0]['name'], 'Private')
        other.action_refresh()
        with self.assertRaises(AccessError):
            other.write({'name': 'Hijacked'})
        with self.assertRaises(AccessError):
            other.unlink()
        with self.assertRaises(AccessError):
            self.watchlist.write({'owner_id': self.bob.id})
        with self.assertRaises(AccessError):
            self.env['eex.connection'].with_user(self.bob).search([])

    def test_company_isolation(self):
        company = self.env['res.company'].create({'name': 'Other company'})
        other_connection = self.env['eex.connection'].create({'name': 'Other', 'company_id': company.id})
        other_market = self.env['eex.market'].create({'connection_id': other_connection.id, 'commodity': 'POWER', 'area': 'FR'})
        instrument = self.env['eex.instrument'].create({'name': 'Other', 'market_id': other_market.id,
            'isin': 'OTHER', 'short_code': 'F7BM', 'maturity': '202610'})
        self.assertNotIn(instrument, self.env['eex.instrument'].with_user(self.alice).search([]))
        with TestCase.assertRaises(self, (AccessError, UserError)):
            with self.env.cr.savepoint():
                self.watchlist.write({'instrument_ids': [(4, instrument.id)]})

    def test_null_zero_negative_and_history(self):
        job = self.job()
        job._store_quotes([self.row(LastPx=0, LowPx=-20.5, TotTrdVol=None)])
        quote = self.instrument.quote_ids
        self.assertEqual(quote.values_json['last'], 0)
        self.assertEqual(quote.values_json['low'], -20.5)
        self.assertIsNone(quote.values_json['volume'])
        samples = self.env['eex.snapshot'].search([('instrument_id', '=', self.instrument.id)])
        self.assertEqual(len(samples), 2)
        job._store_quotes([self.row(LastPx=1)])
        self.assertEqual(self.env['eex.snapshot'].search_count([('instrument_id', '=', self.instrument.id)]), 2)
        job._store_quotes([])
        self.assertEqual(quote.status, 'empty')
        self.assertFalse(quote.values_json)

    def test_api_history_backfill_and_upsert(self):
        history_date = fields.Date.today() - timedelta(days=1)
        job = self.job('hist_stat', history_from=history_date, history_to=history_date, repeat=False)
        row = self.row(TrdDate=str(history_date), LastPx=75.5, OpenPx=70, TotTrdVol=None)
        job._store_history([row], 'stat')
        values = self.env['eex.historical'].search([('instrument_id', '=', self.instrument.id)])
        self.assertEqual(set(values.mapped('metric')), {'last', 'open'})
        self.assertEqual(values.filtered(lambda value: value.metric == 'last').value, 75.5)
        job._store_history([dict(row, LastPx=76.25)], 'stat')
        last = self.env['eex.historical'].search([('instrument_id', '=', self.instrument.id),
                                                  ('metric', '=', 'last')])
        self.assertEqual(len(last), 1)
        self.assertEqual(last.value, 76.25)

    def test_dates_enqueue_latest_historical_trading_days_once(self):
        self.connection.history_backfill_days = 2
        another = self.env['eex.instrument'].create({
            'name': 'DEBM NOV26', 'market_id': self.market.id, 'isin': 'DE000BATCHNOV',
            'short_code': 'DEBM', 'maturity': '202611'})
        self.watchlist.write({'instrument_ids': [(4, another.id)]})
        today = fields.Date.today()
        dates = [str(today - timedelta(days=value)) for value in (4, 3, 2, 0)]
        with patch('odoo.addons.eex_market_data.models.job.EexClient.get', return_value=dates):
            self.job('dates')._execute()
        historical = self.env['eex.job'].search([('kind', 'like', 'hist_%')])
        self.assertEqual(len(historical), 2)
        self.assertFalse(historical.instrument_id)
        stat = historical.filtered(lambda job: job.kind == 'hist_stat')
        data = [self.row(InstrumentISIN=instrument.isin, TrdDate=str(stat.history_from), LastPx=price)
                for instrument, price in ((self.instrument, 80), (another, 90))]
        with patch('odoo.addons.eex_market_data.models.job.EexClient.get', return_value=data) as get:
            stat._execute()
        get.assert_called_once()
        self.assertEqual(get.call_args.args, ('stats', 'derivatives', 'POWER', 'DE'))
        self.assertEqual(set(self.env['eex.historical'].search([]).mapped('instrument_id').ids),
                         {self.instrument.id, another.id})
        self.assertEqual(set(historical.mapped('history_from')), {today - timedelta(days=3)})
        self.assertEqual(set(historical.mapped('history_to')), {today - timedelta(days=2)})
        historical.write({'state': 'done'})
        self.market.history_requested = False
        with patch('odoo.addons.eex_market_data.models.job.EexClient.get', return_value=dates):
            self.job('dates')._execute()
        self.assertTrue(all(job.state == 'done' for job in historical))
        newer_dates = [str(today - timedelta(days=value)) for value in (3, 2, 1, 0)]
        with patch('odoo.addons.eex_market_data.models.job.EexClient.get', return_value=newer_dates):
            self.job('dates')._execute()
        self.assertTrue(all(job.state == 'pending' for job in historical))
        self.assertEqual(set(historical.mapped('history_from')), {today - timedelta(days=2)})
        self.assertEqual(set(historical.mapped('history_to')), {today - timedelta(days=1)})

    def test_history_sweeps_reuse_covered_sessions_until_scope_changes(self):
        jobs = self.env['eex.job']
        today = fields.Date.today()
        dates = [today - timedelta(days=days) for days in (7, 6, 5, 4, 3)]
        scope = str(self.instrument.id)
        job = jobs._enqueue_market_history(self.connection, self.market, 'hist_spr', dates, scope, False)
        with patch('odoo.addons.eex_market_data.models.job.EexClient.get', return_value=[]):
            job._run()
        self.assertEqual(job.state, 'done')
        advanced = dates[1:] + [today - timedelta(days=1)]
        job = jobs._enqueue_market_history(self.connection, self.market, 'hist_spr', advanced, scope, False)
        self.assertEqual(job.history_from, advanced[-3])
        with patch('odoo.addons.eex_market_data.models.job.EexClient.get', return_value=[]):
            job._run()
        jobs._enqueue_market_history(self.connection, self.market, 'hist_spr', advanced, scope, False)
        self.assertEqual(job.state, 'done')
        jobs._enqueue_market_history(self.connection, self.market, 'hist_spr', advanced, scope + ',999', False)
        self.assertEqual(job.history_from, advanced[0])
        self.assertEqual(job.state, 'pending')

    def test_history_action_queues_refresh_and_opens_api_history(self):
        self.market.history_requested = False
        result = self.watchlist.action_history_refresh()
        self.assertTrue(self.market.history_requested)
        self.assertEqual(result['params']['type'], 'success')
        action = self.watchlist.action_history()
        self.assertEqual(action['tag'], 'eex_market_data.history_dashboard')
        self.assertEqual(action['params']['watchlist_id'], self.watchlist.id)
        details = self.watchlist.action_history_details()
        self.assertEqual(details['res_model'], 'eex.historical')
        self.assertEqual([view_type for _view_id, view_type in details['views']], ['graph', 'tree', 'pivot'])
        self.assertIn(self.instrument.id, details['domain'][0][2])
        self.assertIn('/history/export', self.watchlist.action_history_export()['url'])
        self.assertIn('/book/export', self.watchlist.action_book_export()['url'])

    def test_book_yaml_export_matches_eex_data_format(self):
        self.connection.write({'history_backfill_days': 10, 'retention_days': 400})
        yaml = self.watchlist._book_yaml()
        self.assertIn('history_days: 10', yaml)
        self.assertIn('history_keep_days: 400', yaml)
        self.assertIn('commodity: POWER', yaml)
        self.assertIn('market: derivatives', yaml)
        self.assertIn('  - name: "POWER / DE"', yaml)
        self.assertNotIn('name: "Private"', yaml)
        self.assertIn('    area: "DE"', yaml)
        self.assertIn('      - /E.DEBMV26', yaml)

        daily = self.env['eex.instrument'].create({
            'name': 'German day', 'market_id': self.market.id, 'isin': 'DE000TESTDAY',
            'short_code': 'DB17', 'maturity': '202609', 'maturity_type': 'Day'})
        self.watchlist.write({'instrument_ids': [(4, daily.id)]})
        yaml = self.watchlist._book_yaml()
        self.assertIn('      - /E.DB17U26', yaml)

    def test_book_yaml_import_creates_board(self):
        today = fields.Date.today()
        self.instrument.delivery_start = fields.Date.to_date('2026-10-01')
        self.instrument.available = False
        next_month = self.env['eex.instrument'].create({
            'name': 'DEBM NOV26', 'market_id': self.market.id, 'isin': 'DE000IMPORTNOV',
            'short_code': 'DEBM', 'maturity': '202611',
            'delivery_start': fields.Date.to_date('2026-11-01')})
        second_month = self.env['eex.instrument'].create({
            'name': 'DEBM DEC26', 'market_id': self.market.id, 'isin': 'DE000IMPORTDEC',
            'short_code': 'DEBM', 'maturity': '202612',
            'delivery_start': fields.Date.to_date('2026-12-01')})
        later_month = self.env['eex.instrument'].create({
            'name': 'DEBM JAN27', 'market_id': self.market.id, 'isin': 'DE000IMPORTJAN',
            'short_code': 'DEBM', 'maturity': '202701', 'delivery_start': '2027-01-01'})
        daily = self.env['eex.instrument'].create({
            'name': 'German day', 'market_id': self.market.id, 'isin': 'DE000IMPORTDAY',
            'short_code': 'DB09', 'maturity': '202611', 'maturity_type': 'Day',
            'delivery_start': today, 'delivery_end': today})
        payload = '''history_days: 10
history_keep_days: 400
commodity: POWER
market: derivatives

sheets:
  - name: "Imported board"
    area: DE
    instruments:
      - /E.DEBMV26
      - /E.DEBM<1>
      - /E.DB_DAILY
'''
        wizard = self.env['eex.book.import.wizard'].with_user(self.alice).create({
            'file_data': base64.b64encode(payload.encode()), 'filename': 'book.yaml'})
        action = wizard.action_import()
        imported = self.env['eex.watchlist'].with_user(self.alice).search([('name', '=', 'Imported board')])
        self.assertEqual(action['tag'], 'eex_market_data.dashboard')
        self.assertEqual(action['params']['watchlist_id'], imported.id)
        self.assertEqual(imported.instrument_ids, self.instrument)
        self.assertEqual(set(imported._effective_instruments().ids), {self.instrument.id, second_month.id, daily.id})
        self.assertIn('/E.DEBM<1>', imported._book_yaml())
        with self.assertRaises(AccessError):
            imported.series_ids.with_user(self.bob).read(['symbol'])
        next_month.available = False
        self.market.catalogue_checked_at = fields.Datetime.now()
        self.assertEqual(set(imported._effective_instruments().ids), {self.instrument.id, later_month.id, daily.id})

    def test_continuous_week_offsets(self):
        # Week slots repeat each month (DEB1 is week 1 and week 5), so "next week"
        # must come from delivery dates, not from the slot code.
        today = fields.Date.today()
        monday = today - timedelta(days=today.weekday())
        Instrument = self.env['eex.instrument']

        def week(code, start, isin):
            return Instrument.create({
                'name': '%s %s' % (code, start), 'market_id': self.market.id, 'isin': isin,
                'short_code': code, 'maturity': start.strftime('%Y%m%d'), 'maturity_type': 'Week',
                'delivery_start': start, 'delivery_end': start + timedelta(days=6)})
        current = week('DEB1', monday, 'DE000WEEK0001')
        following = week('DEB2', monday + timedelta(days=7), 'DE000WEEK0002')
        week('DEB1', monday + timedelta(days=28), 'DE000WEEK0005')
        week('DEB3', monday + timedelta(days=14), 'DE000WEEK0003')
        self.assertEqual(self.market._resolve_book_symbol('/E.DEB_WEEK'), current)
        self.assertEqual(self.market._resolve_book_symbol('/E.DEB_WEEK<0>'), current)
        self.assertEqual(self.market._resolve_book_symbol('/E.deb_week<1>'), following)
        self.assertEqual(self.market._resolve_book_symbol('/E.DEB_WEEK[1]'), following)
        self.assertFalse(self.market._resolve_book_symbol('/E.DEB_WEEK<9>'))
        series = self.env['eex.watchlist.series'].create({
            'watchlist_id': self.watchlist.id, 'market_id': self.market.id, 'symbol': '/E.DEB_WEEK<1>'})
        self.assertEqual(series.instrument_id, following)
        # Once the current week has passed, <1> rolls to the week after.
        self.market.trade_date = monday + timedelta(days=7)
        self.assertEqual(series.instrument_id.delivery_start, monday + timedelta(days=14))

    def test_history_dashboard_returns_date_by_instrument_tables(self):
        history_date = fields.Date.today() - timedelta(days=1)
        self.env['eex.historical'].create({
            'instrument_id': self.instrument.id, 'kind': 'stat', 'trade_date': history_date,
            'metric': 'last', 'value': 82.75, 'fetched_at': fields.Datetime.now()})
        self.connection.history_backfill_days = 1
        for date, value in ((history_date - timedelta(days=1), 96.0), (history_date, 91.25)):
            self.env['eex.historical'].create({
                'instrument_id': self.instrument.id, 'kind': 'spr', 'trade_date': date,
                'metric': 'settlement', 'value': value, 'fetched_at': fields.Datetime.now()})
        data = self.watchlist.with_user(self.alice).history_dashboard_data(self.watchlist.id, 'last')
        self.assertEqual(data['metric_label'], 'Last trade')
        self.assertEqual(data['tables'][0]['instruments'][0]['name'], self.instrument.name)
        self.assertEqual(data['tables'][0]['rows'][0]['date'], str(history_date))
        self.assertEqual(data['tables'][0]['rows'][0]['values'], [82.75])
        fallback = self.watchlist.with_user(self.alice).history_dashboard_data(self.watchlist.id, 'invalid')
        self.assertEqual(fallback['metric'], 'settlement')
        self.assertEqual(fallback['tables'][0]['rows'], [{'date': str(history_date), 'values': [91.25]}])

    def test_shared_queue_deduplicates(self):
        self.env['eex.watchlist'].with_user(self.bob).create({'name': 'Bob', 'instrument_ids': [(6, 0, self.instrument.ids)]})
        self.market.dates_checked_at = fields.Datetime.now()
        self.env['eex.job']._schedule()
        self.assertEqual(self.env['eex.job'].search_count([('market_id', '=', self.market.id), ('kind', '=', 'stat')]), 1)
        self.watchlist.action_refresh()
        previous = self.watchlist.last_scheduled
        self.env['eex.job']._schedule()
        self.assertEqual(self.watchlist.last_scheduled, previous)

    def test_missing_token_job_requeues_after_restore(self):
        job = self.job()
        job.write({'state': 'failed', 'message': 'Configure a valid EEX access token on the server.',
                   'last_attempt': fields.Datetime.now() - timedelta(minutes=10)})
        with patch.dict(os.environ, {'EEX_API_TOKEN': ''}):
            self.job()
            self.assertEqual(job.state, 'failed')
        with patch.dict(os.environ, {'EEX_API_TOKEN': 'restored'}):
            self.job()
            self.assertEqual(job.state, 'pending')
            self.assertFalse(job.message)
        job.write({'state': 'failed', 'message': 'The EEX subscription does not permit this request.'})
        with patch.dict(os.environ, {'EEX_API_TOKEN': 'restored'}):
            self.job()
            self.assertEqual(job.state, 'failed')

    def test_worker_keeps_last_good_data_on_error(self):
        job = self.job()
        job._store_quotes([self.row(LastPx=45)])
        fetched = self.instrument.quote_ids.fetched_at
        self.market.dates_checked_at = fields.Datetime.now()
        self.watchlist.sudo().write({'refresh_interval': 0, 'refresh_requested': False})
        with patch('odoo.addons.eex_market_data.models.job.EexClient.get', side_effect=EexError('Not entitled')):
            self.env['eex.job']._cron_collect()
        self.assertEqual(job.state, 'failed')
        self.assertEqual(self.instrument.quote_ids.fetched_at, fetched)
        self.assertEqual(self.instrument.quote_ids.values_json['last'], 45)
        data = self.watchlist.dashboard_data(self.watchlist.id)
        self.assertEqual(data['rows'][0]['feeds']['stat']['status'], 'error')

    def test_stale_previous_day_and_source_times(self):
        self.market.trade_date = fields.Date.today() - timedelta(days=1)
        job = self.job('tob')
        job._store_quotes([self.row(BidPx=0, AskPx=-1, Tm='2026-09-15T12:00:00+02:00')])
        data = self.watchlist.dashboard_data(self.watchlist.id)
        feed = data['rows'][0]['feeds']['tob']
        self.assertEqual(feed['status'], 'previous_day')
        self.assertEqual(feed['source_at'], '2026-09-15 10:00:00')
        self.instrument.quote_ids.fetched_at = fields.Datetime.now() - timedelta(hours=2)
        data = self.watchlist.dashboard_data(self.watchlist.id)
        self.assertEqual(data['rows'][0]['feeds']['tob']['status'], 'stale')
        self.assertIn('collection_progress', data)

    def test_board_columns_are_configurable_and_complete(self):
        data = self.watchlist.dashboard_data(self.watchlist.id)
        keys = {column['key'] for column in data['columns']}
        self.assertTrue({'name', 'market', 'maturity', 'delivery_start', 'last', 'bid',
                         'settlement', 'stat_status', 'tob_fetched_at', 'spr_status'} <= keys)
        self.watchlist.write({'show_isin': True, 'show_expiry_date': True,
                              'show_tob_source_at': True, 'show_last': False})
        data = self.watchlist.dashboard_data(self.watchlist.id)
        columns = {column['key']: column for column in data['columns']}
        self.assertIn('isin', columns)
        self.assertIn('expiry_date', columns)
        self.assertIn('tob_source_at', columns)
        self.assertNotIn('last', columns)
        self.assertEqual(data['rows'][0]['isin'], self.instrument.isin)
        self.assertEqual(data['board_refresh_interval'], 60)
        with self.assertRaises(ValidationError):
            with self.env.cr.savepoint():
                self.watchlist.write({field_name: False for field_name in self.watchlist._fields
                                      if field_name.startswith('show_')})

    def test_catalogue_import_excludes_options_and_spreads(self):
        row = self.row(ShortCode='DEBM', Maturity=202610, ProductType='Future', Currency='EUR', UOM='MWh')
        with patch('odoo.addons.eex_market_data.models.job.EexClient.get', return_value=[row,
                   dict(row, InstrumentISIN='OPTION', ProductType='Option'),
                   dict(row, InstrumentISIN='SPREAD', InstrumentType='Futures Spread')]):
            self.job('catalogue')._execute()
        self.assertEqual(self.env['eex.instrument'].search_count([('market_id', '=', self.market.id)]), 1)

    def test_empty_catalogue_does_not_remove_instruments(self):
        with patch('odoo.addons.eex_market_data.models.job.EexClient.get', return_value=[]):
            with self.assertRaises(EexError):
                self.job('catalogue')._execute()
        self.assertTrue(self.instrument.available)

    def test_bad_trade_date_preserves_cache(self):
        job = self.job()
        job._store_quotes([self.row(LastPx=50)])
        with self.assertRaises(EexError):
            job._store_quotes([self.row(LastPx=99, TrdDate='2020-01-01')])
        self.assertEqual(self.instrument.quote_ids.values_json['last'], 50)

    def test_service_fast_stats_and_delta_use_the_authorized_cache(self):
        jobs = self.env['eex.job']
        self.connection.fast_last = True
        self.env['ir.config_parameter'].set_param('eex_market_data.service_collector', '1')
        self.market.trade_date = datetime.now(pytz.timezone('Europe/Berlin')).date()
        job = self.job()
        job.write({'state': 'done', 'last_attempt': fields.Datetime.now() - timedelta(seconds=11)})
        with patch('odoo.addons.eex_market_data.models.job.EexClient.get') as get:
            jobs._cron_collect()
            get.assert_not_called()
        jobs._schedule_fast_stats()
        self.assertEqual(job.state, 'pending')
        with patch('odoo.addons.eex_market_data.models.job.EexClient.get', return_value=[self.row(LastPx=0)]):
            with patch.object(type(self.env['bus.bus']), '_sendone') as push:
                job._run()
        push.assert_called_once_with(self.market._price_channel(), 'eex/latest', self.market.id)
        delta = self.watchlist.dashboard_latest(self.watchlist.id, [self.market.id])
        self.assertEqual(delta['rows'][0]['feed']['values']['last'], 0)
        self.assertEqual(self.watchlist.dashboard_latest(self.watchlist.id, [999999])['rows'], [])
        with self.assertRaises(AccessError):
            self.watchlist.with_user(self.bob).dashboard_latest(self.watchlist.id, [self.market.id])

    def test_manual_refresh_and_interval_validation(self):
        self.watchlist.write({'refresh_interval': 0})
        self.watchlist.action_refresh()
        self.assertTrue(self.watchlist.refresh_requested)
        with self.assertRaises(ValidationError):
            with self.env.cr.savepoint():
                self.watchlist.write({'refresh_interval': 2})
        with self.assertRaises(ValidationError):
            with self.env.cr.savepoint():
                self.connection.write({'history_backfill_days': 0})
        with self.assertRaises(ValidationError):
            with self.env.cr.savepoint():
                self.connection.write({'board_refresh_interval': 2})

    def test_manual_refresh_skips_watchlist_interval_but_keeps_minimum(self):
        self.market.dates_checked_at = fields.Datetime.now()
        watchlist = self.watchlist.sudo()
        watchlist.write({'refresh_interval': 3600, 'refresh_requested': False,
                         'last_scheduled': fields.Datetime.now() - timedelta(seconds=120)})
        previous = watchlist.last_scheduled
        self.env['eex.job']._schedule()
        self.assertEqual(watchlist.last_scheduled, previous, 'Interval not reached and no request.')
        triggers = self.env['ir.cron.trigger'].search_count([])
        self.watchlist.action_refresh()
        self.assertGreater(self.env['ir.cron.trigger'].search_count([]), triggers,
                           'A refresh request wakes the collector immediately.')
        self.env['eex.job']._schedule()
        self.assertNotEqual(watchlist.last_scheduled, previous)
        self.assertFalse(watchlist.refresh_requested)
        self.assertTrue(self.env['eex.job'].search([('market_id', '=', self.market.id), ('kind', '=', 'stat')]))
        # Within the administrator minimum the request waits.
        watchlist.write({'refresh_requested': True,
                         'last_scheduled': fields.Datetime.now() - timedelta(seconds=20)})
        recent = watchlist.last_scheduled
        self.env['eex.job']._schedule()
        self.assertEqual(watchlist.last_scheduled, recent)
        self.assertTrue(watchlist.refresh_requested)

    def test_schedule_tolerates_cron_drift(self):
        self.market.dates_checked_at = fields.Datetime.now()
        watchlist = self.watchlist.sudo()
        watchlist.write({'refresh_interval': 60, 'refresh_requested': False,
                         'last_scheduled': fields.Datetime.now() - timedelta(seconds=55)})
        previous = watchlist.last_scheduled
        self.env['eex.job']._schedule()
        self.assertNotEqual(watchlist.last_scheduled, previous)

    def test_thirty_second_collection(self):
        with self.assertRaises(ValidationError):
            self.connection.minimum_refresh = 20
        with self.assertRaises(ValidationError):
            self.watchlist.write({'refresh_interval': 20})
        self.connection.minimum_refresh = 30
        self.market.dates_checked_at = fields.Datetime.now()
        watchlist = self.watchlist.sudo()
        watchlist.write({'refresh_interval': 30, 'refresh_requested': False,
                         'last_scheduled': fields.Datetime.now() - timedelta(seconds=20)})
        previous = watchlist.last_scheduled
        self.env['eex.job']._schedule()
        self.assertEqual(watchlist.last_scheduled, previous, 'Not due before 30 s minus 5 s tolerance.')
        watchlist.last_scheduled = fields.Datetime.now() - timedelta(seconds=26)
        self.env['eex.job']._schedule()
        self.assertNotEqual(watchlist.last_scheduled, previous)
        # Cron wakes itself for the next 30 s target instead of the next minute.
        self.env['eex.job'].search([]).write({'state': 'done'})
        triggers = self.env['ir.cron.trigger'].search_count([])
        with patch('odoo.addons.eex_market_data.models.job.EexClient.get', return_value=[]):
            self.env['eex.job']._cron_collect()
        self.assertGreater(self.env['ir.cron.trigger'].search_count([]), triggers)
        due = self.env['eex.job']._next_watchlist_due()
        self.assertLessEqual(due, fields.Datetime.now() + timedelta(seconds=30))

    def test_live_jobs_run_before_history(self):
        yesterday = fields.Date.today() - timedelta(days=1)
        history = self.job('hist_stat', history_from=yesterday, history_to=yesterday)
        history.next_run = fields.Datetime.now() - timedelta(hours=1)
        live = self.job('stat')
        self.assertLess(live.priority, history.priority)
        first = self.env['eex.job'].search([('state', '=', 'pending')], limit=1)
        self.assertEqual(first, live)

    def test_worker_collects_and_stores_quotes(self):
        self.market.dates_checked_at = fields.Datetime.now()
        self.watchlist.sudo().write({'refresh_requested': True, 'last_scheduled': False})
        with patch('odoo.addons.eex_market_data.models.job.EexClient.get',
                   return_value=[self.row(LastPx=81.5, BidPx=81, AskPx=82, Px=80)]), \
                patch('odoo.addons.eex_market_data.services.client.time.sleep'):
            self.env['eex.job']._cron_collect()
        jobs = self.env['eex.job'].search([('market_id', '=', self.market.id), ('kind', 'in', ('stat', 'tob', 'spr'))])
        self.assertEqual(set(jobs.mapped('state')), {'done'})
        values = {quote.kind: quote.values_json for quote in self.instrument.quote_ids}
        self.assertEqual(values['stat']['last'], 81.5)
        self.assertEqual(values['spr']['settlement'], 80)

    def test_owner_edits_rolling_contracts_in_form(self):
        from odoo.tests.common import Form
        with Form(self.watchlist.with_user(self.alice)) as form:
            with form.series_ids.new() as line:
                line.market_id = self.market
                line.symbol = ' /e.debm<0> '
        series = self.watchlist.series_ids
        self.assertEqual(series.symbol, '/E.DEBM<0>')
        self.assertEqual(series.instrument_id, self.instrument)
        series.with_user(self.alice).write({'symbol': '/E.DEBM<1>'})
        self.assertFalse(series.instrument_id)
        with self.assertRaises(ValidationError):
            series.with_user(self.alice).write({'symbol': '/E.DEBMV26'})
        self.watchlist.write({'shared': True})
        with self.assertRaises(AccessError):
            series.with_user(self.bob).write({'symbol': '/E.DEBM'})
        with self.assertRaises(AccessError):
            self.env['eex.watchlist.series'].with_user(self.bob).create({
                'watchlist_id': self.watchlist.id, 'market_id': self.market.id, 'symbol': '/E.DEBM'})

    def test_outage_errors_never_park_jobs(self):
        job = self.job()
        job.write({'attempts': 9, 'next_run': fields.Datetime.now()})
        with patch('odoo.addons.eex_market_data.models.job.EexClient.get',
                   side_effect=EexError('EEX returned HTTP 500.', True)):
            job._run()
        self.assertEqual(job.state, 'pending')
        self.assertLessEqual(job.next_run, fields.Datetime.now() + timedelta(seconds=900))
        # Jobs parked by older releases, or by permanent errors, are rechecked hourly.
        job.write({'state': 'failed', 'last_attempt': fields.Datetime.now() - timedelta(minutes=30)})
        self.job()
        self.assertEqual(job.state, 'failed')
        job.write({'last_attempt': fields.Datetime.now() - timedelta(hours=2)})
        self.job()
        self.assertEqual(job.state, 'pending')
        self.assertLessEqual(job.next_run, fields.Datetime.now())

    def test_dashboard_version_changes_when_values_arrive(self):
        board = self.watchlist.with_user(self.alice)
        before = board.dashboard_version(self.watchlist.id)
        self.assertTrue(before)
        self.job()._store_quotes([self.row(LastPx=60)])
        self.assertNotEqual(board.dashboard_version(self.watchlist.id), before)
        with self.assertRaises(AccessError):
            self.watchlist.with_user(self.bob).dashboard_version(self.watchlist.id)
