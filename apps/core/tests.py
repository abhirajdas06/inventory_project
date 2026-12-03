from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory

from django.core.management import call_command
from django.test import TestCase
from django.contrib.auth.models import User
from django.urls import reverse
from openpyxl import load_workbook

from apps.core.importers import HEADER_MAPS, IMPORT_LABELS, import_combined_stock_out_row
from apps.core.models import Product, RolePermission, SpareCategory, UserProfile
from apps.core.permissions import has_permission
from apps.inventory.models import InventoryTransaction


def xlsx_text(response):
    """All cell values of an Excel download, as one string (for assertIn)."""
    from io import BytesIO
    from openpyxl import load_workbook
    book = load_workbook(BytesIO(response.content), read_only=True)
    return '\n'.join(' | '.join('' if v is None else str(v) for v in row)
                     for ws in book.worksheets for row in ws.iter_rows(values_only=True))


class StockOutImportTests(TestCase):
    def test_every_category_has_a_stock_out_template(self):
        for base in ('battery', 'card', 'cpu', 'harddisk', 'memory',
                     'railkit', 'sfp', 'networking_spare', 'controller', 'server'):
            key = f'{base}_stock_out'
            self.assertIn(key, HEADER_MAPS, f'Missing stock-out template for {base}')
            self.assertIn(key, IMPORT_LABELS)
            base_headers = list(HEADER_MAPS[base].keys())
            combined_headers = list(HEADER_MAPS[key].keys())
            # Stock In columns must come first, unchanged and in order.
            self.assertEqual(combined_headers[:len(base_headers)], base_headers)
            # Appended Stock Out columns at the end.
            self.assertEqual(
                combined_headers[len(base_headers):],
                ['Client Name', 'Invoice No', 'OLF / DC No', 'Stock Status', 'Stock Out Date'],
            )

    def test_combined_card_stock_out_creates_product_stock_in_and_stock_out(self):
        row = {
            'brand': 'INTEL',
            'oem': 'OEM',
            'brand_model_no': 'X520',
            'interface': 'FC',
            'part_no': 'PN-1',
            'alt_part_no': '',
            'serial_no': 'CARD-SO-1',
            'brand_serial_no_1': 'CARD-SO-1',
            'capacity': '',
            'port': '',
            'barcode': 'BC-SO-1',
            'location': 'Rack 1',
            'reference_location': '',
            'remark': '',
            'store_location': 'WH1',
            'stock_status': 'LIVE',
            # appended stock-out columns:
            'so_client_name': 'Acme',
            'so_invoice_no': 'INV-9',
            'so_olf_dc_number': 'OLF-9',
            'so_stock_status': 'SALE',
            'so_stock_out_date': '2026-06-26',
        }
        product = import_combined_stock_out_row('card', row)
        self.assertIsInstance(product, Product)

        txns = InventoryTransaction.objects.filter(product=product).order_by('created_at')
        types = list(txns.values_list('transaction_type', flat=True))
        self.assertIn('IN', types)
        self.assertEqual(types[-1], 'OUT')

        out = txns.filter(transaction_type='OUT').latest('created_at')
        self.assertEqual(out.stock_status, 'SALE')
        self.assertEqual(out.client_name, 'Acme')
        self.assertEqual(out.invoice_no, 'INV-9')
        self.assertEqual(out.olf_dc_number, 'OLF-9')
        self.assertEqual(str(out.stock_out_date), '2026-06-26')


class RoleSettingsTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(username='settings-admin', password='pass12345')
        UserProfile.objects.create(user=self.admin, role='ADMIN')
        self.stock_in = User.objects.create_user(username='settings-stock-in', password='pass12345')
        UserProfile.objects.create(user=self.stock_in, role='STOCK_IN')

    def test_custom_role_permissions_control_authorization(self):
        self.assertFalse(has_permission(self.stock_in, 'stock_out'))
        RolePermission.objects.create(role='STOCK_IN', permissions=['stock_in', 'stock_out'])
        self.assertTrue(has_permission(self.stock_in, 'stock_out'))

    def test_admin_can_save_role_permission_settings(self):
        self.client.force_login(self.admin)
        response = self.client.post(reverse('role_permission_settings'), {
            'role': 'AUDIT', 'audit': 'on', 'audit_view': 'on',
        })
        self.assertRedirects(response, reverse('role_permission_settings') + '?open=AUDIT')
        self.assertEqual(RolePermission.objects.get(role='AUDIT').permissions, ['audit', 'audit_view'])


class DailyExportTests(TestCase):
    def test_daily_inventory_export_command_writes_both_workbooks(self):
        with TemporaryDirectory() as tmpdir:
            call_command('export_daily_inventory', output_dir=tmpdir, verbosity=0)
            export_root = Path(tmpdir) / 'exports' / date.today().isoformat()
            live_file = export_root / f'inventory-live-{date.today().isoformat()}.xlsx'
            sold_file = export_root / f'inventory-stocked_out-{date.today().isoformat()}.xlsx'

            self.assertTrue(live_file.exists())
            self.assertTrue(sold_file.exists())

            live_wb = load_workbook(live_file, read_only=True)
            sold_wb = load_workbook(sold_file, read_only=True)
            self.assertIn('Server', live_wb.sheetnames)
            self.assertIn('Server', sold_wb.sheetnames)
            live_wb.close()
            sold_wb.close()

    def test_daily_export_email_sends_both_workbooks(self):
        from django.core import mail
        from django.test import override_settings

        with TemporaryDirectory() as tmpdir:
            with override_settings(
                EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
                DAILY_REPORT_RECIPIENTS=['abhiraj@zacocomputer.com'],
            ):
                call_command('export_daily_inventory', '--email',
                             output_dir=tmpdir, verbosity=0)
                # Sent as two separate emails (live, stocked-out) so one large
                # attachment timing out doesn't take the other down with it.
                self.assertEqual(len(mail.outbox), 2)
                for message in mail.outbox:
                    self.assertEqual(set(message.to), {'abhiraj@zacocomputer.com', 'nazim@zacocomputer.com'})
                    self.assertEqual(len(message.attachments), 1)
                    self.assertTrue(message.attachments[0][0].endswith('.xlsx'))
                subjects = {m.subject for m in mail.outbox}
                self.assertTrue(any('Live' in s for s in subjects))
                self.assertTrue(any('Stocked Out' in s for s in subjects))


# ── Daily report recipients, import-friendly export, failure e-mails ─────────
import tempfile
from io import BytesIO
from unittest import mock

from django.core.mail import EmailMessage

from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from openpyxl import Workbook

from apps.core.importers import REQUIRED_HEADERS, process_import_chunk, start_import_job
from apps.core.models import ReportRecipient
from apps.core.notifications import get_recipients
from apps.core.reporting import export_daily_inventory_snapshots, send_daily_inventory_email
from apps.servers.models import Server

LOCMEM = 'django.core.mail.backends.locmem.EmailBackend'


def _xlsx_upload(headers, rows, sheet='Sheet1', extra_sheet_first=False):
    wb = Workbook()
    ws = wb.active
    if extra_sheet_first:
        ws.title = 'Other'
        ws = wb.create_sheet(sheet)
    else:
        ws.title = sheet
    ws.append(headers)
    for r in rows:
        ws.append(r)
    buf = BytesIO()
    wb.save(buf)
    return SimpleUploadedFile('data.xlsx', buf.getvalue())


def _row(headers, **values):
    return [values.get(h, '') for h in headers]


def _run_import(key, upload):
    job = start_import_job(key, upload, None)
    while job.status != 'DONE':
        job = process_import_chunk(job, chunk_size=100)
    return job


class ReportRecipientTests(TestCase):
    def test_default_recipients_seeded(self):
        self.assertEqual(
            set(get_recipients('DAILY_REPORT')),
            {'abhiraj@zacocomputer.com', 'nazim@zacocomputer.com'},
        )
        self.assertEqual(get_recipients('FAILURE_ALERT'), ['abhiraj@zacocomputer.com'])

    def test_recipients_are_configurable_and_inactive_ones_skipped(self):
        ReportRecipient.objects.filter(email='nazim@zacocomputer.com').update(is_active=False)
        ReportRecipient.objects.create(email='new@zacocomputer.com', kind='DAILY_REPORT')
        self.assertEqual(
            set(get_recipients('DAILY_REPORT')),
            {'abhiraj@zacocomputer.com', 'new@zacocomputer.com'},
        )

    @override_settings(EMAIL_BACKEND=LOCMEM)
    def test_daily_email_goes_to_every_configured_recipient(self):
        with TemporaryDirectory() as tmp:
            result = send_daily_inventory_email(output_dir=tmp)
        self.assertTrue(result['sent'])
        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual(
            set(mail.outbox[0].to),
            {'abhiraj@zacocomputer.com', 'nazim@zacocomputer.com'},
        )
        self.assertEqual(len(mail.outbox[0].attachments), 1)

    @override_settings(EMAIL_BACKEND='django.core.mail.backends.console.EmailBackend')
    def test_console_backend_is_reported_as_not_sent(self):
        with TemporaryDirectory() as tmp:
            result = send_daily_inventory_email(output_dir=tmp)
        self.assertFalse(result['sent'])
        self.assertIn('SMTP is not configured', result['reason'])


class DailyEmailRetryTests(TestCase):
    """A dropped/timed-out SMTP connection (the exact failure from the
    production incident: SMTPServerDisconnected mid-send of a large
    attachment) is retried with a fresh connection instead of failing the
    whole nightly job outright."""

    def setUp(self):
        override = override_settings(EMAIL_BACKEND=LOCMEM)
        override.enable()
        self.addCleanup(override.disable)
        self._sleep_patch = mock.patch('apps.core.reporting.time.sleep')
        self._sleep_patch.start()
        self.addCleanup(self._sleep_patch.stop)

    def test_transient_smtp_disconnect_is_retried_and_succeeds(self):
        from smtplib import SMTPServerDisconnected
        real_send = EmailMessage.send
        calls = {'n': 0}

        def flaky_send(self, *a, **k):
            calls['n'] += 1
            if calls['n'] == 1:
                raise SMTPServerDisconnected('Server not connected')
            return real_send(self, *a, **k)

        with mock.patch.object(EmailMessage, 'send', flaky_send):
            with TemporaryDirectory() as tmp:
                result = send_daily_inventory_email(output_dir=tmp)
        self.assertTrue(result['sent'])
        self.assertNotIn('partial_failure', result)
        self.assertGreaterEqual(calls['n'], 3)  # 2 reports, one retried once

    def test_persistent_failure_on_one_report_is_a_partial_success(self):
        from smtplib import SMTPServerDisconnected
        real_send = EmailMessage.send

        def always_fail_live_only(self, *a, **k):
            if 'Live' in self.subject:
                raise SMTPServerDisconnected('Server not connected')
            return real_send(self, *a, **k)

        with mock.patch.object(EmailMessage, 'send', always_fail_live_only):
            with TemporaryDirectory() as tmp:
                result = send_daily_inventory_email(output_dir=tmp)
        self.assertTrue(result['sent'])  # the stocked-out report still went out
        self.assertIn('live', result['partial_failure'])

    def test_all_reports_failing_raises_so_the_job_alerts_and_exits_nonzero(self):
        with mock.patch.object(EmailMessage, 'send', side_effect=TimeoutError('timed out')):
            with TemporaryDirectory() as tmp:
                with self.assertRaises(RuntimeError):
                    send_daily_inventory_email(output_dir=tmp)

    def test_partial_failure_via_command_sends_alert_but_does_not_raise(self):
        from smtplib import SMTPServerDisconnected
        real_send = EmailMessage.send

        def always_fail_live_only(self, *a, **k):
            if 'Live' in self.subject:
                raise SMTPServerDisconnected('Server not connected')
            return real_send(self, *a, **k)

        with mock.patch.object(EmailMessage, 'send', always_fail_live_only):
            with TemporaryDirectory() as tmp:
                call_command('export_daily_inventory', '--email', output_dir=tmp, verbosity=0)
        # One alert for the failed "live" report, plus the successful "stocked_out" report email.
        alert = next(m for m in mail.outbox if 'partially sent' in m.subject)
        self.assertIn('live', alert.body)
        self.assertEqual(alert.to, ['abhiraj@zacocomputer.com'])


@override_settings(EMAIL_BACKEND=LOCMEM)
class ExportImportRoundTripTests(TestCase):
    """The nightly workbooks must be re-importable as-is."""

    def setUp(self):
        override = override_settings(MEDIA_ROOT=tempfile.mkdtemp())
        override.enable()
        self.addCleanup(override.disable)

    def _seed(self):
        mem_headers = list(HEADER_MAPS['memory'])
        _run_import('memory', _xlsx_upload(mem_headers, [
            _row(mem_headers, Brand='SAMSUNG', Model='M393', Size='16GB', **{
                'Serial No': 'MEM-LIVE-1', 'QTY': 1, 'Barcode': 'BC-1', 'Location': 'Rack 1'}),
            _row(mem_headers, Brand='SAMSUNG', Model='M393', Size='16GB', **{
                'Serial No': 'MEM-BAD-1', 'QTY': 1, 'Barcode': 'BC-2', 'Stock In Status': 'FAULTY'}),
        ]))

        so_headers = list(HEADER_MAPS['memory_stock_out'])
        _run_import('memory_stock_out', _xlsx_upload(so_headers, [
            _row(so_headers, Brand='HYNIX', Model='HMA', Size='8GB', **{
                'Serial No': 'MEM-SOLD-1', 'QTY': 1, 'Barcode': 'BC-3', 'Client Name': 'Acme',
                'Invoice No': 'INV-1', 'OLF / DC No': 'DC-1', 'Stock Status': 'SALE',
                'Stock Out Date': '2026-06-26'}),
        ]))

        srv_headers = list(HEADER_MAPS['server'])

        def srv(spare, serial, part='', parent=''):
            return _row(srv_headers, **{
                'Testing Date': '2026-06-01', 'Tested by/FE name': 'SAMIR',
                'Machine Type': 'RACK SERVER', 'Machine no': 'M-1',
                'System Service Tag No': 'TAG123', 'Model': 'R630', 'Spares Type': spare,
                'Part No': part, 'Serial No': serial, 'QTY': 1,
                'Working/Not working': 'WORKING', 'Location': 'Rack 2',
                'Parent-child Location': parent})
        _run_import('server', _xlsx_upload(srv_headers, [
            srv('CABINET', 'TAG123'),
            srv('MOTHER BOARD', 'MB-1', 'PN-MB', 'TAG123'),
            srv('MEMORY', 'SRV-MEM-1', 'PN-MEM', 'TAG123'),
        ]))

    def test_export_headers_match_import_templates(self):
        self._seed()
        with TemporaryDirectory() as tmp:
            outputs = export_daily_inventory_snapshots(output_dir=tmp)
            live = load_workbook(outputs['live'], read_only=True)
            sold = load_workbook(outputs['stocked_out'], read_only=True)

            def headers_of(wb, key):
                return [c.value for c in next(wb[IMPORT_LABELS[key]].iter_rows(max_row=1))]

            for key in ('battery', 'card', 'cpu', 'harddisk', 'memory',
                        'networking_spare', 'railkit', 'sfp'):
                self.assertEqual(headers_of(live, key), list(HEADER_MAPS[key]))
                self.assertEqual(headers_of(sold, key), list(HEADER_MAPS[f'{key}_stock_out']))
            for wb, suffix in ((live, ''), (sold, '_stock_out')):
                for key in ('controller', 'server'):
                    missing = REQUIRED_HEADERS[key + suffix] - set(headers_of(wb, key))
                    self.assertFalse(missing, f'{key}{suffix} missing {missing}')
            live.close()
            sold.close()

    def test_exported_files_reimport_cleanly_after_data_is_wiped(self):
        self._seed()
        with TemporaryDirectory() as tmp:
            outputs = export_daily_inventory_snapshots(output_dir=tmp)
            live_bytes = Path(outputs['live']).read_bytes()
            sold_bytes = Path(outputs['stocked_out']).read_bytes()

        InventoryTransaction.objects.all().delete()
        Server.objects.all().delete()
        Product.objects.all().delete()
        self.assertEqual(Product.objects.count(), 0)

        # The SAME file is uploaded for every category; the matching sheet is read.
        for key, data in (('memory', live_bytes), ('server', live_bytes),
                          ('memory_stock_out', sold_bytes)):
            job = _run_import(key, SimpleUploadedFile('same.xlsx', data))
            self.assertEqual(job.error_count, 0, f'{key}: {job.errors}')
            self.assertGreater(job.success_count, 0, key)
        self.assertEqual(len(mail.outbox), 0)  # no failure mail on a clean import

        sold = InventoryTransaction.objects.filter(
            product__serial_no='MEM-SOLD-1').order_by('-created_at').first()
        self.assertEqual((sold.transaction_type, sold.client_name), ('OUT', 'Acme'))
        bad = InventoryTransaction.objects.filter(
            product__serial_no='MEM-BAD-1').order_by('-created_at').first()
        self.assertEqual(bad.stock_status, 'FAULTY')
        self.assertTrue(Product.objects.filter(serial_no='MEM-LIVE-1').exists())
        self.assertEqual(Server.objects.get(service_tag='TAG123').components.count(), 3)

    def test_multi_sheet_workbook_reads_sheet_matching_category(self):
        headers = list(HEADER_MAPS['memory'])
        up = _xlsx_upload(headers, [_row(headers, Brand='SAMSUNG')],
                          sheet='Memory', extra_sheet_first=True)
        self.assertEqual(start_import_job('memory', up, None).total_rows, 1)


@override_settings(EMAIL_BACKEND=LOCMEM)
class FailureEmailTests(TestCase):
    def setUp(self):
        override = override_settings(MEDIA_ROOT=tempfile.mkdtemp())
        override.enable()
        self.addCleanup(override.disable)

    def test_missing_columns_mails_reason(self):
        with self.assertRaises(ValueError):
            start_import_job('memory', _xlsx_upload(['Wrong'], [['x']]), None)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ['abhiraj@zacocomputer.com'])
        self.assertIn('Missing columns', mail.outbox[0].body)

    def test_row_errors_mail_row_numbers_and_reason(self):
        headers = list(HEADER_MAPS['server'])
        job = _run_import('server', _xlsx_upload(headers, [_row(headers, Model='R630')]))
        self.assertEqual(job.error_count, 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ['abhiraj@zacocomputer.com'])
        self.assertIn('Row 2', mail.outbox[0].body)
        self.assertIn('Service Tag', mail.outbox[0].body)

    def test_clean_import_sends_no_mail(self):
        headers = list(HEADER_MAPS['memory'])
        _run_import('memory', _xlsx_upload(headers, [_row(headers, Brand='SAMSUNG')]))
        self.assertEqual(len(mail.outbox), 0)

    def test_nightly_command_failure_mails_alert_and_reraises(self):
        with mock.patch('apps.core.management.commands.export_daily_inventory.send_daily_inventory_email',
                        side_effect=RuntimeError('SMTP down')):
            with self.assertRaises(RuntimeError):
                call_command('export_daily_inventory', '--email', verbosity=0)
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('SMTP down', mail.outbox[0].body)
        self.assertEqual(mail.outbox[0].to, ['abhiraj@zacocomputer.com'])


class RolePermissionUiTests(TestCase):
    """Buttons / menu items must follow the saved Role Settings, not role names."""

    def setUp(self):
        self.user = User.objects.create_user(username='ui-stock-in', password='pass12345')
        UserProfile.objects.create(user=self.user, role='STOCK_IN')
        self.client.force_login(self.user)

    def _page(self):
        return self.client.get(reverse('dashboard')).content.decode()

    def test_granting_stock_out_to_stock_in_role_shows_stock_out_button_flag(self):
        self.assertIn('const canStockOut = false;', self._page())
        RolePermission.objects.create(role='STOCK_IN', permissions=['stock_in', 'stock_out'])
        self.assertIn('const canStockOut = true;', self._page())

    def test_revoking_permission_hides_flag_and_menu_items(self):
        page = self._page()
        self.assertIn('const canMap = true;', page)
        self.assertIn(reverse('add_server'), page)
        self.assertIn(reverse('sales_return_history'), page)
        RolePermission.objects.create(role='STOCK_IN', permissions=['audit_view'])
        page = self._page()
        self.assertIn('const canMap = false;', page)
        self.assertNotIn(reverse('add_server'), page)
        self.assertNotIn(reverse('sales_return_history'), page)
        self.assertIn(reverse('audit_report'), page)

    def test_admin_role_customisation_is_honoured_but_keeps_user_management(self):
        admin = User.objects.create_user(username='ui-admin', password='pass12345', is_superuser=True)
        UserProfile.objects.create(user=admin, role='ADMIN')
        RolePermission.objects.create(role='ADMIN', permissions=['stock_in'])
        self.assertTrue(has_permission(admin, 'stock_in'))
        self.assertTrue(has_permission(admin, 'user_management'))
        self.assertFalse(has_permission(admin, 'stock_out'))


class ListFilterTests(TestCase):
    """Status / store / brand / date filters behave the same on every list."""

    def setUp(self):
        from apps.categories.models import Card
        from apps.core.models import Brand, SpareCategory
        self.user = User.objects.create_superuser(username='flt', password='pass12345', email='f@example.com')
        UserProfile.objects.create(user=self.user, role='ADMIN')
        self.client.force_login(self.user)
        cat = SpareCategory.objects.create(name='CARD')
        self.dell = Brand.objects.create(name='DELL')
        self.hp = Brand.objects.create(name='HP')

        def card(serial, brand, status, store, out=False, out_status='SALE', out_date=None):
            p = Product.objects.create(category=cat, serial_no=serial, name=serial)
            Card.objects.create(product=p, brand=brand, brand_serial_no_1=serial)
            InventoryTransaction.objects.create(product=p, transaction_type='IN', store_location=store, stock_status=status)
            if out:
                InventoryTransaction.objects.create(
                    product=p, transaction_type='OUT', store_location=store,
                    stock_status=out_status, stock_out_date=out_date)
            return p
        card('C-LIVE-DELL-WH1', self.dell, 'LIVE', 'WH1')
        card('C-FAULTY-DELL-WH2', self.dell, 'FAULTY', 'WH2')
        card('C-FAULTY-HP-WH1', self.hp, 'FAULTY', 'WH1')
        card('C-SCRAP-HP-WH2', self.hp, 'SCRAP', 'WH2')
        card('C-SOLD-1', self.dell, 'LIVE', 'WH1', out=True, out_status='SALE', out_date='2026-01-10')
        card('C-SOLD-2', self.dell, 'LIVE', 'WH1', out=True, out_status='RENT', out_date='2026-03-10')

    def serials(self, url, **params):
        res = self.client.get(url, params)
        self.assertEqual(res.status_code, 200)
        html = res.content.decode()
        return {s for s in ('C-LIVE-DELL-WH1', 'C-FAULTY-DELL-WH2', 'C-FAULTY-HP-WH1', 'C-SCRAP-HP-WH2',
                            'C-SOLD-1', 'C-SOLD-2') if s in html}

    def test_live_list_filters_and_combinations(self):
        url = reverse('card_list')
        self.assertEqual(len(self.serials(url)), 4)  # sold cards never show in the live list
        self.assertEqual(self.serials(url, status='FAULTY'), {'C-FAULTY-DELL-WH2', 'C-FAULTY-HP-WH1'})
        self.assertEqual(self.serials(url, store='WH2'), {'C-FAULTY-DELL-WH2', 'C-SCRAP-HP-WH2'})
        self.assertEqual(self.serials(url, brand=self.hp.pk), {'C-FAULTY-HP-WH1', 'C-SCRAP-HP-WH2'})
        self.assertEqual(self.serials(url, status='FAULTY', store='WH2'), {'C-FAULTY-DELL-WH2'})
        self.assertEqual(self.serials(url, status='SCRAP', brand=self.dell.pk), set())
        self.assertEqual(self.serials(url, q='SCRAP'), {'C-SCRAP-HP-WH2'})
        self.assertEqual(self.serials(url, q='FAULTY', store='WH1'), {'C-FAULTY-HP-WH1'})

    def test_invalid_filter_values_are_ignored_not_errors(self):
        url = reverse('card_list')
        self.assertEqual(len(self.serials(url, status='NOPE', store='XX', brand='abc', date_from='garbage')), 4)

    def test_sold_list_status_and_date_filters(self):
        url = reverse('inventory_sold', args=['card'])
        self.assertEqual(self.serials(url), {'C-SOLD-1'})                      # opens on SALE
        self.assertEqual(self.serials(url, status=''), {'C-SOLD-1', 'C-SOLD-2'})  # "All statuses"
        self.assertEqual(self.serials(url, status='RENT'), {'C-SOLD-2'})
        self.assertEqual(self.serials(url, status='', date_from='2026-02-01'), {'C-SOLD-2'})
        self.assertEqual(self.serials(url, status='', date_to='2026-02-01'), {'C-SOLD-1'})
        self.assertEqual(self.serials(url, status='', date_from='2026-01-01', date_to='2026-12-31'),
                         {'C-SOLD-1', 'C-SOLD-2'})

    def test_faulty_list_only_faulty_and_damaged_with_filters(self):
        url = reverse('inventory_faulty', args=['card'])
        self.assertEqual(self.serials(url), {'C-FAULTY-DELL-WH2', 'C-FAULTY-HP-WH1'})
        self.assertEqual(self.serials(url, store='WH1'), {'C-FAULTY-HP-WH1'})
        self.assertEqual(self.serials(url, status='SCRAP'), {'C-FAULTY-DELL-WH2', 'C-FAULTY-HP-WH1'})  # invalid here -> ignored

    def test_pagination_links_keep_filters(self):
        from apps.categories.models import Card
        from apps.core.models import SpareCategory
        cat = SpareCategory.objects.get(name='CARD')
        for i in range(60):
            p = Product.objects.create(category=cat, serial_no=f'BULK-{i}', name=f'BULK-{i}')
            Card.objects.create(product=p, brand=self.dell, brand_serial_no_1=f'BULK-{i}')
            InventoryTransaction.objects.create(product=p, transaction_type='IN', store_location='WH3', stock_status='TESTING')
        html = self.client.get(reverse('card_list'), {'status': 'TESTING', 'store': 'WH3'}).content.decode()
        self.assertIn('status=TESTING', html)
        self.assertIn('page=2', html)
        page2 = self.client.get(reverse('card_list'), {'status': 'TESTING', 'store': 'WH3', 'page': 2})
        self.assertEqual(page2.context['total_count'], 60)
        self.assertEqual(len(page2.context['cards']), 10)

    def test_every_list_page_renders_with_filters(self):
        for name, args in (('spare_list', []), ('cpu_list', []), ('memory_list', []), ('sfp_list', []),
                           ('railkit_list', []), ('harddisk_list', []), ('controller_list', []),
                           ('networking_spare_list', []), ('server_list', []), ('server_empty_list', []),
                           ('server_out_list', []), ('server_faulty_list', []), ('spare_out_report', []),
                           ('frozen_inventory_list', []), ('inventory_sold', ['memory']),
                           ('inventory_faulty', ['sfp']), ('stock_out_status_list', ['TESTING'])):
            for params in ({}, {'status': 'FAULTY', 'store': 'WH1', 'q': 'x', 'date_from': '2026-01-01'}):
                res = self.client.get(reverse(name, args=args), params)
                self.assertEqual(res.status_code, 200, f'{name} {params}')


class LegendFilterTests(ListFilterTests):
    """The topbar colour legend chips act as one-click filters."""

    def chip_href(self, html, label):
        import re
        m = re.search(r'<a class="legend-item[^"]*"(?: href="([^"]*)")?\s+title="[^"]*"><i class="legend-swatch"[^>]*></i>%s</a>' % label, html)
        self.assertIsNotNone(m, label)
        return m.group(1) or ''

    def test_chips_link_to_status_filter_on_supporting_lists(self):
        html = self.client.get(reverse('card_list')).content.decode()
        self.assertIn('status=FAULTY', self.chip_href(html, 'Faulty'))
        self.assertIn('status=SCRAP', self.chip_href(html, 'Scrap'))

    def test_active_chip_clears_and_keeps_other_filters(self):
        html = self.client.get(reverse('card_list'), {'status': 'FAULTY', 'store': 'WH1'}).content.decode()
        href = self.chip_href(html, 'Faulty')
        self.assertIn('status=&', href + '&')
        self.assertIn('store=WH1', href)
        self.assertNotIn('status=FAULTY', href)
        self.assertIn('status=DAMAGED', self.chip_href(html, 'Damaged'))
        self.assertIn('store=WH1', self.chip_href(html, 'Damaged'))

    def test_chip_disabled_when_page_cannot_filter_it(self):
        html = self.client.get(reverse('inventory_faulty', args=['card'])).content.decode()
        self.assertTrue(self.chip_href(html, 'Faulty'))
        self.assertEqual(self.chip_href(html, 'Scrap'), '')

    def test_empty_chip_switches_server_tabs(self):
        html = self.client.get(reverse('server_list'), {'q': 'r630'}).content.decode()
        href = self.chip_href(html, 'Empty')
        self.assertTrue(href.startswith(reverse('server_empty_list')))
        self.assertIn('q=r630', href)
        html = self.client.get(reverse('server_empty_list')).content.decode()
        self.assertTrue(self.chip_href(html, 'Empty').startswith(reverse('server_list')))

    def test_chip_filter_actually_filters(self):
        res = self.client.get(reverse('card_list'), {'status': 'SCRAP'})
        self.assertEqual(self.serials(reverse('card_list'), status='SCRAP'), {'C-SCRAP-HP-WH2'})


@override_settings(EMAIL_BACKEND=LOCMEM)
class ServerHardDiskImportTests(TestCase):
    def test_hard_disk_row_keeps_machine_model(self):
        from apps.categories.models import HardDisk
        with override_settings(MEDIA_ROOT=tempfile.mkdtemp()):
            headers = list(HEADER_MAPS['server'])

            def row(spare, serial, parent=''):
                return _row(headers, **{
                    'Machine Type': 'STORAGE', 'System Service Tag No': 'ST1', 'Model': 'IBM V7000',
                    'Spares Type': spare, 'Serial No': serial, 'QTY': 1, 'Parent-child Location': parent})
            job = _run_import('server', _xlsx_upload(headers, [row('CABINET', 'ST1'), row('HARD DISK', 'HDD-1', 'ST1')]))
        self.assertEqual(job.error_count, 0, job.errors)
        self.assertEqual(HardDisk.objects.get(product__serial_no='HDD-1').model, 'IBM V7000')


class InstalledInTests(TestCase):
    def setUp(self):
        from apps.categories.models import Card
        from apps.core.models import SpareCategory
        from apps.servers.models import Server, ServerComponent
        self.user = User.objects.create_superuser(username='inst', password='pass12345', email='i@example.com')
        UserProfile.objects.create(user=self.user, role='ADMIN')
        self.client.force_login(self.user)
        cat = SpareCategory.objects.create(name='CARD')
        cab = SpareCategory.objects.create(name='CABINET')

        def card(serial):
            p = Product.objects.create(category=cat, serial_no=serial, name=serial)
            Card.objects.create(product=p, brand_serial_no_1=serial)
            InventoryTransaction.objects.create(product=p, transaction_type='IN', store_location='WH1', stock_status='LIVE')
            return p
        self.loose = card('LOOSE-1')
        self.inside = card('INSIDE-1')
        self.sold_inside = card('SOLD-INSIDE-1')
        cabinet = Product.objects.create(category=cab, serial_no='SRV-CAB', name='cab')
        self.server = Server.objects.create(service_tag='TAG9', model='R630', machine_no='M-9', product=cabinet)
        ServerComponent.objects.create(server=self.server, product=self.inside, spare_type='CARD', serial_no='INSIDE-1')
        ServerComponent.objects.create(server=self.server, product=self.sold_inside, spare_type='CARD', serial_no='SOLD-INSIDE-1')
        InventoryTransaction.objects.create(product=self.sold_inside, transaction_type='OUT', store_location='WH1', stock_status='SALE')

    def test_bulk_lookup_returns_only_installed_products(self):
        ids = f'{self.loose.id},{self.inside.id},{self.sold_inside.id},abc,'
        data = self.client.get(reverse('installed_in'), {'ids': ids}).json()
        self.assertNotIn(str(self.loose.id), data)
        info = data[str(self.inside.id)]
        self.assertEqual((info['type'], info['out']), ('server', False))
        self.assertIn('TAG9', info['label'])
        self.assertTrue(data[str(self.sold_inside.id)]['out'])
        self.assertEqual(self.client.get(reverse('installed_in')).json(), {})

    def test_controller_membership(self):
        from apps.categories.models import Controller, Spare
        from apps.core.models import SpareCategory
        cp = Product.objects.create(category=SpareCategory.objects.get(name='CARD'), serial_no='CTRL-1', name='ctrl')
        ctrl = Controller.objects.create(product=cp, model='P440')
        sp = Product.objects.create(category=SpareCategory.objects.get(name='CARD'), serial_no='BAT-1', name='bat')
        Spare.objects.create(product=sp, controller=ctrl)
        data = self.client.get(reverse('installed_in'), {'ids': str(sp.id)}).json()
        self.assertEqual(data[str(sp.id)]['type'], 'controller')
        self.assertIn('P440', data[str(sp.id)]['label'])

    def test_installed_filter_on_lists(self):
        url = reverse('card_list')
        def found(**p):
            html = self.client.get(url, p).content.decode()
            return {s for s in ('LOOSE-1', 'INSIDE-1') if s in html}
        self.assertEqual(found(), {'LOOSE-1', 'INSIDE-1'})
        self.assertEqual(found(installed='yes'), {'INSIDE-1'})
        self.assertEqual(found(installed='no'), {'LOOSE-1'})
        self.assertEqual(found(installed='garbage'), {'LOOSE-1', 'INSIDE-1'})

    def test_pages_ship_the_installed_in_hooks(self):
        html = self.client.get(reverse('card_list')).content.decode()
        self.assertIn('/inventory/installed-in/', html)
        self.assertIn('installed-in-notice', html)
        self.assertIn('Installed</a>', html)


@override_settings(EMAIL_BACKEND=LOCMEM)
class BarcodeStockOutImportTests(TestCase):
    """The plain "Stock Out" import: 6 columns, barcode only, any category."""

    HEADERS = ['Barcode No', 'Client Name', 'Invoice No', 'OLF / DC No', 'Stock Status', 'Stock Out Date']

    def setUp(self):
        from apps.categories.models import Card, Controller, HardDisk, Memory
        from apps.core.models import SpareCategory
        override = override_settings(MEDIA_ROOT=tempfile.mkdtemp())
        override.enable()
        self.addCleanup(override.disable)
        cat = SpareCategory.objects.create(name='MIXED')

        def prod(serial, store='WH2'):
            p = Product.objects.create(category=cat, serial_no=serial, name=serial)
            InventoryTransaction.objects.create(product=p, transaction_type='IN', store_location=store, stock_status='LIVE')
            return p
        self.card = prod('S-CARD'); Card.objects.create(product=self.card, barcode='BC-CARD')
        self.mem = prod('S-MEM'); Memory.objects.create(product=self.mem, barcode='BC-MEM')
        self.hdd = prod('S-HDD'); HardDisk.objects.create(product=self.hdd, barcode='BC-HDD', tray_barcode='TRAY-1')
        self.ctrl = prod('S-CTRL'); Controller.objects.create(product=self.ctrl, model='P440', barcode='BC-CTRL')

    def run_rows(self, rows):
        return _run_import('stock_out', _xlsx_upload(self.HEADERS, rows))

    def latest(self, product):
        return product.transactions.order_by('-created_at', '-id').first()

    def test_template_has_exactly_the_six_columns(self):
        self.assertEqual(list(HEADER_MAPS['stock_out']), self.HEADERS)

    def test_stocks_out_by_barcode_in_any_category_and_reports_missing(self):
        job = self.run_rows([
            ['BC-CARD', 'Acme', 'INV-1', 'DC-1', 'SALE', '2026-06-26'],
            ['bc-mem', 'Beta', 'INV-2', 'DC-2', 'RENT', '26/06/2026'],
            ['NOPE-1', 'X', '', '', 'SALE', ''],
            ['TRAY-1', 'Gamma', 'INV-3', '', 'SALE', ''],
            ['BC-CTRL', 'Delta', '', '', '', ''],
            ['NOPE-2', '', '', '', '', ''],
        ])
        self.assertEqual((job.success_count, job.error_count), (4, 2))
        errors = ' | '.join(e['error'] for e in job.errors)
        self.assertIn('Barcode "NOPE-1" not found', errors)
        self.assertIn('Barcode "NOPE-2" not found', errors)
        self.assertEqual([e['row'] for e in job.errors], [4, 7])
        card = self.latest(self.card)
        self.assertEqual((card.transaction_type, card.client_name, card.invoice_no, card.olf_dc_number, card.stock_status),
                         ('OUT', 'Acme', 'INV-1', 'DC-1', 'SALE'))
        self.assertEqual(str(card.stock_out_date), '2026-06-26')
        self.assertEqual(card.store_location, 'WH1')          # the warehouse chosen on the import page
        mem = self.latest(self.mem)
        self.assertEqual((mem.stock_status, str(mem.stock_out_date)), ('RENT', '2026-06-26'))
        self.assertEqual(self.latest(self.hdd).transaction_type, 'OUT')
        ctrl = self.latest(self.ctrl)
        self.assertEqual((ctrl.transaction_type, ctrl.stock_status), ('OUT', 'SALE'))   # blank status -> SALE
        # the failure mail names the barcodes
        self.assertIn('NOPE-1', mail.outbox[0].body)

    def test_already_stocked_out_and_bad_date_are_row_errors(self):
        job = self.run_rows([
            ['BC-CARD', 'Acme', '', '', 'SALE', ''],
            ['BC-CARD', 'Acme', '', '', 'SALE', ''],
            ['BC-MEM', 'Acme', '', '', 'SALE', 'not-a-date'],
        ])
        self.assertEqual((job.success_count, job.error_count), (1, 2))
        text = ' | '.join(e['error'] for e in job.errors)
        self.assertIn('already stocked out', text)
        self.assertIn('Invalid Stock Out Date', text)
        self.assertEqual(self.latest(self.mem).transaction_type, 'IN')

    def test_barcode_column_is_required_others_optional(self):
        with self.assertRaises(ValueError):
            start_import_job('stock_out', _xlsx_upload(['Client Name'], [['x']]), None)
        job = _run_import('stock_out', _xlsx_upload(['Barcode No', 'Client Name'], [['BC-CARD', 'x']]))
        self.assertEqual((job.success_count, job.error_count), (1, 0))


class StockOutTemplateDownloadTests(TestCase):
    def test_stock_out_templates_start_with_barcode_no(self):
        user = User.objects.create_superuser(username='tpl', password='pass12345', email='t@example.com')
        UserProfile.objects.create(user=user, role='ADMIN')
        self.client.force_login(user)
        expected = ['Barcode No', 'Client Name', 'Invoice No', 'OLF / DC No', 'Stock Status', 'Stock Out Date']
        for key in ('stock_out_columns', 'stock_out'):
            res = self.client.get(reverse('inventory_import_template', args=[key]))
            ws = load_workbook(BytesIO(res.content)).active
            self.assertEqual([c.value for c in ws[1]], expected, key)


# ---- Spare sub-categories split + dashboard cards ----
from apps.categories.spare_subcategories import SPARE_SUBCATEGORIES, spare_kind_key, spare_subcategory_q
from apps.core.dashboard_stats import card_data, dashboard_registry, kind_overview


class SpareSubcategoryPartitionTests(TestCase):
    """Every SpareCategory name variant lands in exactly one sub-category --
    the whole point of the split."""

    def _spare(self, category_name, barcode):
        cat = SpareCategory.objects.get_or_create(name=category_name)[0]
        p = Product.objects.create(category=cat, serial_no=barcode, name=barcode)
        from apps.categories.models import Spare
        Spare.objects.create(product=p, barcode=barcode)
        InventoryTransaction.objects.create(product=p, transaction_type='IN', store_location='WH1', stock_status='LIVE')
        return p

    def test_known_spellings_and_typos_map_to_the_right_subcategory(self):
        cases = [
            ('CABLE', 'cable'), ('FIBER CABLE', 'cable'),
            ('BATTERY', 'battery'),
            ('COOLING FAN', 'cooling_fan'), ('COOILING FAN', 'cooling_fan'), ('COOLINGFAN', 'cooling_fan'),
            ('POWER SUPPLY', 'power_supply'), ('POWERSUPPLY', 'power_supply'),
            ('IO BOARD', 'io_board'), ('PASSTHRU CARD', 'io_board'), ('PROCESSOR BOARD', 'io_board'),
            ('MOTHER BOARD', 'motherboard'),
            ('SOME RANDOM THING NOBODY LISTED', 'miscellaneous'),
        ]
        for i, (cat_name, expected_slug) in enumerate(cases):
            p = self._spare(cat_name, f'BC-{i}')
            for slug in SPARE_SUBCATEGORIES:
                from apps.categories.models import Spare
                matched = Spare.objects.filter(spare_subcategory_q(slug), product=p).exists()
                self.assertEqual(matched, slug == expected_slug, f'{cat_name} vs {slug}')

    def test_every_subcategory_is_mutually_exclusive_and_exhaustive(self):
        from apps.categories.models import Spare
        names = ['CABLE', 'BATTERY', 'MOTHER BOARD', 'RANDOM ONE', 'RANDOM TWO', 'VRM', 'HEAT SINK']
        for i, name in enumerate(names):
            self._spare(name, f'EX-{i}')
        total = Spare.objects.count()
        counted = 0
        seen_ids = set()
        for slug in SPARE_SUBCATEGORIES:
            ids = set(Spare.objects.filter(spare_subcategory_q(slug)).values_list('id', flat=True))
            self.assertFalse(ids & seen_ids, f'{slug} overlaps a previous sub-category')
            seen_ids |= ids
            counted += len(ids)
        self.assertEqual(counted, total)
        self.assertEqual(len(seen_ids), total)


@override_settings(EMAIL_BACKEND=LOCMEM)
class SpareSubcategoryImportTests(TestCase):
    HEADERS = ['Brand', 'Model', 'Part No', 'Alt Part No', 'Serial No', 'Alt Serial. no',
               'Specs', 'QTY', 'Barcode No', 'Location', 'Reference Location', 'Remark(describe exact issue)']

    def setUp(self):
        override = override_settings(MEDIA_ROOT=tempfile.mkdtemp())
        override.enable()
        self.addCleanup(override.disable)

    def test_stock_in_forces_the_canonical_category_no_product_column_needed(self):
        from apps.categories.models import Spare
        job = _run_import('spare_motherboard', _xlsx_upload(self.HEADERS, [
            _row(self.HEADERS, Brand='DELL', **{'Serial No': 'MB-SN-1', 'Barcode No': 'MB-BC-1'}),
        ]))
        self.assertEqual((job.success_count, job.error_count), (1, 0))
        spare = Spare.objects.get(barcode='MB-BC-1')
        self.assertEqual(spare.product.category.name, 'MOTHER BOARD')

    def test_miscellaneous_import_keeps_each_rows_own_product_as_its_category(self):
        from apps.categories.models import Spare
        headers = ['Product'] + self.HEADERS
        job = _run_import('spare_miscellaneous', _xlsx_upload(headers, [
            _row(headers, Product='FRONT BEZEL', Brand='DELL', **{'Serial No': 'MISC-SN-1', 'Barcode No': 'MISC-BC-1'}),
            _row(headers, Product='CARTRIDGE', Brand='HP', **{'Serial No': 'MISC-SN-2', 'Barcode No': 'MISC-BC-2'}),
            _row(headers, Product='', Brand='', **{'Serial No': 'MISC-SN-3', 'Barcode No': 'MISC-BC-3'}),
        ]))
        self.assertEqual((job.success_count, job.error_count), (3, 0), job.errors)
        self.assertEqual(Spare.objects.get(barcode='MISC-BC-1').product.category.name, 'FRONT BEZEL')
        self.assertEqual(Spare.objects.get(barcode='MISC-BC-2').product.category.name, 'CARTRIDGE')
        self.assertEqual(Spare.objects.get(barcode='MISC-BC-3').product.category.name, 'MISCELLANEOUS')

    def test_case_insensitive_headers_from_real_world_files_are_accepted(self):
        messy_headers = ['Brand', 'Model', 'Part no', 'Alt part no', 'Serial no', 'Alt serial. no',
                         'Specs', 'Qty', 'Barcode no', 'Location', 'Reference location', 'Remark(describe exact issue)']
        job = _run_import('spare_power_supply', _xlsx_upload(messy_headers, [
            _row(messy_headers, Brand='HP', **{'Serial no': 'PS-1', 'Barcode no': 'PS-BC-1', 'Qty': 2}),
        ]))
        self.assertEqual((job.success_count, job.error_count), (1, 0), job.errors)

    def test_combined_stock_out_variant_is_generated_and_works(self):
        headers = list(HEADER_MAPS['spare_vrm_stock_out'])
        self.assertIn('Client Name', headers)
        job = _run_import('spare_vrm_stock_out', _xlsx_upload(headers, [
            _row(headers, Brand='DELL', **{
                'Serial No': 'VRM-1', 'Barcode No': 'VRM-BC-1',
                'Client Name': 'Acme', 'Stock Status': 'SALE',
            }),
        ]))
        self.assertEqual((job.success_count, job.error_count), (1, 0), job.errors)
        txn = InventoryTransaction.objects.filter(product__serial_no='VRM-1').order_by('-created_at').first()
        self.assertEqual((txn.transaction_type, txn.client_name), ('OUT', 'Acme'))

    def test_import_page_lists_all_19_categories(self):
        for slug, cfg in SPARE_SUBCATEGORIES.items():
            key = spare_kind_key(slug)
            self.assertIn(key, IMPORT_LABELS)
            self.assertEqual(IMPORT_LABELS[key], cfg['label'])
            self.assertIn(f'{key}_stock_out', IMPORT_LABELS)


class SpareSubcategoryRoutingTests(TestCase):
    """Live/sold/faulty pages for one sub-category never leak another's rows."""

    def setUp(self):
        self.user = User.objects.create_superuser(username='subcat', password='pass12345', email='s@example.com')
        UserProfile.objects.create(user=self.user, role='ADMIN')
        self.client.force_login(self.user)
        from apps.categories.models import Spare

        def spare(cat_name, serial, out=False):
            cat = SpareCategory.objects.get_or_create(name=cat_name)[0]
            p = Product.objects.create(category=cat, serial_no=serial, name=serial)
            Spare.objects.create(product=p, barcode=serial)
            InventoryTransaction.objects.create(product=p, transaction_type='IN', store_location='WH1', stock_status='LIVE')
            if out:
                InventoryTransaction.objects.create(product=p, transaction_type='OUT', store_location='WH1', stock_status='SALE')
            return p
        self.cable = spare('CABLE', 'ROUTE-CABLE-1')
        self.battery = spare('BATTERY', 'ROUTE-BATTERY-1')
        self.sold_cable = spare('CABLE', 'ROUTE-CABLE-SOLD', out=True)

    def test_live_list_shows_only_its_own_category(self):
        html = self.client.get(reverse('spare_subcategory_list', args=['spare_cable'])).content.decode()
        self.assertIn('ROUTE-CABLE-1', html)
        self.assertNotIn('ROUTE-BATTERY-1', html)
        self.assertNotIn('ROUTE-CABLE-SOLD', html)  # sold, not live

    def test_sold_list_scoped_to_category(self):
        html = self.client.get(reverse('inventory_sold', args=['spare_cable']), {'status': ''}).content.decode()
        self.assertIn('ROUTE-CABLE-SOLD', html)
        self.assertNotIn('ROUTE-BATTERY-1', html)

    def test_export_scoped_to_category(self):
        csv = xlsx_text(self.client.get(reverse('inventory_export', args=['spare_cable', 'live'])))
        self.assertIn('ROUTE-CABLE-1', csv)
        self.assertNotIn('ROUTE-BATTERY-1', csv)

    def test_unknown_kind_404s(self):
        self.assertEqual(self.client.get('/spare/spares/spare_not_a_real_one/').status_code, 404)


class DashboardCardTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_superuser(username='dash', password='pass12345', email='d@example.com')
        UserProfile.objects.create(user=self.user, role='ADMIN')
        self.client.force_login(self.user)
        from apps.categories.models import Spare

        cat = SpareCategory.objects.get_or_create(name='BATTERY')[0]
        for i, (status, store, out) in enumerate([
            ('LIVE', 'WH1', False), ('LIVE', 'WH1', False), ('FAULTY', 'WH2', False),
            ('SALE', 'WH1', True), ('SCRAP', 'WH1', True),
        ]):
            p = Product.objects.create(category=cat, serial_no=f'DASH-{i}', name=f'DASH-{i}')
            Spare.objects.create(product=p, barcode=f'DASH-BC-{i}')
            InventoryTransaction.objects.create(
                product=p, transaction_type='OUT' if out else 'IN',
                store_location=store, stock_status=status,
            )

    def test_kind_overview_matches_dashboard_and_endpoint(self):
        overview = card_data('spare_battery')
        self.assertEqual(overview['total'], 5)
        self.assertEqual(overview['in_stock'], 3)
        self.assertEqual(overview['sold'], 2)
        self.assertEqual(overview['faulty_damaged_in_stock'], 1)
        self.assertEqual(overview['faulty_damaged_scrap_out'], 1)
        self.assertEqual({s['store']: s['count'] for s in overview['by_store']}, {'WH1': 2, 'WH2': 1})

    def test_dashboard_page_and_detail_endpoint_agree(self):
        page = self.client.get(reverse('dashboard'))
        self.assertEqual(page.status_code, 200)
        detail = self.client.get(reverse('dashboard_card_detail', args=['spare_battery'])).json()
        self.assertEqual(detail['total'], 5)
        self.assertEqual(detail['list_url'], reverse('spare_subcategory_list', args=['spare_battery']))
        self.assertEqual(detail['sold_url'], reverse('inventory_sold', args=['spare_battery']))

    def test_unknown_card_404s(self):
        self.assertEqual(self.client.get(reverse('dashboard_card_detail', args=['nope'])).status_code, 404)

    def test_registry_covers_every_subcategory_and_server(self):
        registry = dashboard_registry()
        from apps.servers.groups import SERVER_GROUPS
        for slug in SERVER_GROUPS:
            self.assertIn(f'server_{slug}', registry)
        for slug in SPARE_SUBCATEGORIES:
            self.assertIn(spare_kind_key(slug), registry)


class SpareNavContextTests(TestCase):
    def test_nav_context_present_on_every_page(self):
        user = User.objects.create_superuser(username='navtest', password='pass12345', email='n@example.com')
        UserProfile.objects.create(user=user, role='ADMIN')
        self.client.force_login(user)
        html = self.client.get(reverse('dashboard')).content.decode()
        self.assertIn('Add Cable', html)
        self.assertIn('Add Battery', html)


class MiscellaneousCatchAllTests(TestCase):
    """The exact product names from the real MISCELLANEOUS sheet, plus the
    IO Board group, pinned so a future change to the match sets can't
    silently misroute them."""

    MISC_NAMES = [
        'BATTERY BACKUP UNIT', 'BATTERY CARRIER', 'CARTRIDGE', 'FLASH DRIVE',
        'FRONT BEZEL', 'INTEL AC 8265 DUAL BAND 802.11', 'KEYBOARD',
        'LOGIC ACCESSORY CACHE', 'MOUSE', 'RAID KEY', 'TOE KEY',
    ]
    IO_BOARD_NAMES = ['IO BOARD', 'PASSTHRU CARD', 'PROCESSOR BOARD']

    def _spare_for(self, category_name):
        cat = SpareCategory.objects.get_or_create(name=category_name)[0]
        p = Product.objects.create(category=cat, serial_no=f'MISC-{category_name[:12]}', name=category_name)
        from apps.categories.models import Spare
        spare = Spare.objects.create(product=p, barcode=f'MISC-BC-{category_name[:12]}')
        InventoryTransaction.objects.create(product=p, transaction_type='IN', store_location='WH1', stock_status='LIVE')
        return spare

    def _subcategory_of(self, spare):
        hits = [slug for slug in SPARE_SUBCATEGORIES
                if type(spare).objects.filter(spare_subcategory_q(slug), pk=spare.pk).exists()]
        self.assertEqual(len(hits), 1, f'{spare.product.category.name} matched {hits}')
        return hits[0]

    def test_every_misc_sheet_name_lands_in_miscellaneous(self):
        for name in self.MISC_NAMES:
            spare = self._spare_for(name)
            self.assertEqual(self._subcategory_of(spare), 'miscellaneous', name)

    def test_io_board_group_lands_in_io_board(self):
        for name in self.IO_BOARD_NAMES:
            spare = self._spare_for(name)
            self.assertEqual(self._subcategory_of(spare), 'io_board', name)

    def test_miscellaneous_live_list_shows_these_items(self):
        user = User.objects.create_superuser(username='misctest', password='pass12345', email='m@example.com')
        UserProfile.objects.create(user=user, role='ADMIN')
        self.client.force_login(user)
        for name in self.MISC_NAMES:
            self._spare_for(name)
        html = self.client.get(reverse('spare_subcategory_list', args=['spare_miscellaneous'])).content.decode()
        for name in self.MISC_NAMES:
            self.assertIn(f'MISC-{name[:12]}', html)


class DedicatedLookalikeSpareTests(TestCase):
    """CARD/PROCESSOR/HARD DISK/MEMORY/SFP Spare rows (almost always a
    Controller's own child component, via Spare.controller) are excluded
    from every spare sub-category (including Miscellaneous) and shown
    read-only on the matching dedicated list page instead."""

    def setUp(self):
        from apps.categories.models import Controller, Spare
        self.user = User.objects.create_superuser(username='lookalike', password='pass12345', email='l@example.com')
        UserProfile.objects.create(user=self.user, role='ADMIN')
        self.client.force_login(self.user)

        ctrl_cat = SpareCategory.objects.create(name='CONTROLLER')
        ctrl_product = Product.objects.create(category=ctrl_cat, serial_no='CTRL-LOOK-1', name='ctrl')
        self.controller = Controller.objects.create(product=ctrl_product, model='P440')

        card_cat = SpareCategory.objects.create(name='CARD')
        p = Product.objects.create(category=card_cat, serial_no='LOOK-CARD-1', name='LOOK-CARD-1')
        self.spare = Spare.objects.create(product=p, barcode='LOOK-CARD-BC-1', controller=self.controller)
        InventoryTransaction.objects.create(product=p, transaction_type='IN', store_location='WH1', stock_status='LIVE')

    def test_excluded_from_every_spare_subcategory(self):
        for slug in SPARE_SUBCATEGORIES:
            self.assertFalse(
                type(self.spare).objects.filter(spare_subcategory_q(slug), pk=self.spare.pk).exists(), slug)

    def test_shown_on_the_card_list_page_not_the_miscellaneous_page(self):
        card_html = self.client.get(reverse('card_list')).content.decode()
        self.assertIn('LOOK-CARD-1', card_html)
        self.assertIn('Also recorded as Spare parts under "Card"', card_html)
        self.assertIn('Controller: P440', card_html)

        misc_html = self.client.get(reverse('spare_subcategory_list', args=['spare_miscellaneous'])).content.decode()
        self.assertNotIn('LOOK-CARD-1', misc_html)

    def test_stocked_out_lookalike_spares_are_not_shown(self):
        InventoryTransaction.objects.create(
            product=self.spare.product, transaction_type='OUT', store_location='WH1', stock_status='SALE')
        card_html = self.client.get(reverse('card_list')).content.decode()
        self.assertNotIn('LOOK-CARD-1', card_html)


class SpareSubcategorySearchAndUniversalSearchTests(TestCase):
    """The live search box on a spare sub-category page must actually filter,
    and universal search must return each item once, labelled with its real
    category — not once per sub-category, all saying the sub-category name."""

    def setUp(self):
        from apps.categories.models import Spare
        self.user = User.objects.create_superuser(username='search', password='pass12345', email='se@example.com')
        UserProfile.objects.create(user=self.user, role='ADMIN')
        self.client.force_login(self.user)
        misc_cat = SpareCategory.objects.get_or_create(name='FRONT BEZEL')[0]
        self.p1 = Product.objects.create(category=misc_cat, serial_no='SEARCHME-1', name='Front bezel A')
        self.s1 = Spare.objects.create(product=self.p1, barcode='MMISCA000456')
        InventoryTransaction.objects.create(product=self.p1, transaction_type='IN', store_location='WH1', stock_status='LIVE')

        self.p2 = Product.objects.create(category=misc_cat, serial_no='OTHERITEM-1', name='Front bezel B')
        Spare.objects.create(product=self.p2, barcode='UNRELATED-BC')
        InventoryTransaction.objects.create(product=self.p2, transaction_type='IN', store_location='WH1', stock_status='LIVE')

    def test_live_list_search_box_actually_filters(self):
        url = reverse('spare_subcategory_list', args=['spare_miscellaneous'])
        unfiltered = self.client.get(url).content.decode()
        self.assertIn('SEARCHME-1', unfiltered)
        self.assertIn('OTHERITEM-1', unfiltered)

        filtered = self.client.get(url, {'q': 'MMISCA000456'}).content.decode()
        self.assertIn('SEARCHME-1', filtered)
        self.assertNotIn('OTHERITEM-1', filtered)

    def test_universal_search_returns_one_result_not_nineteen(self):
        data = self.client.get(reverse('universal_search'), {'q': 'MMISCA000456'}).json()
        matches = [r for r in data['results'] if r['product_id'] == self.p1.id]
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]['type'], 'FRONT BEZEL')  # real category, not "Miscellaneous"

    def test_universal_search_type_reflects_real_category_for_every_subcategory(self):
        from apps.categories.models import Spare
        cable_cat = SpareCategory.objects.get_or_create(name='CABLE')[0]
        p = Product.objects.create(category=cable_cat, serial_no='CABLESEARCH-1', name='Cable X')
        Spare.objects.create(product=p, barcode='CABLESEARCH-BC')
        InventoryTransaction.objects.create(product=p, transaction_type='IN', store_location='WH1', stock_status='LIVE')

        data = self.client.get(reverse('universal_search'), {'q': 'CABLESEARCH'}).json()
        matches = [r for r in data['results'] if r['product_id'] == p.id]
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]['type'], 'CABLE')


class HardDiskSizeSplitTests(TestCase):
    """Hard Disk is split into 2.5" and 3.5" — same HardDisk model and
    fields, scoped by its own `size` field. No import changes needed: the
    existing single Hard Disk import already reads Size(2.5/3.5) per row."""

    def setUp(self):
        from apps.categories.models import HardDisk
        self.user = User.objects.create_superuser(username='hddsplit', password='pass12345', email='h@example.com')
        UserProfile.objects.create(user=self.user, role='ADMIN')
        self.client.force_login(self.user)
        cat = SpareCategory.objects.get_or_create(name='HARD DISK')[0]

        def hdd(serial, size):
            p = Product.objects.create(category=cat, serial_no=serial, name=serial)
            HardDisk.objects.create(product=p, size=size, barcode=f'{serial}-BC')
            InventoryTransaction.objects.create(product=p, transaction_type='IN', store_location='WH1', stock_status='LIVE')
            return p
        self.p25 = hdd('HDD-25-1', '2.5')
        self.p35 = hdd('HDD-35-1', '3.5')

    def test_25_and_35_lists_are_mutually_exclusive(self):
        html25 = self.client.get(reverse('harddisk_25_list')).content.decode()
        self.assertIn('HDD-25-1', html25)
        self.assertNotIn('HDD-35-1', html25)

        html35 = self.client.get(reverse('harddisk_35_list')).content.decode()
        self.assertIn('HDD-35-1', html35)
        self.assertNotIn('HDD-25-1', html35)

    def test_combined_list_still_shows_both(self):
        html = self.client.get(reverse('harddisk_list')).content.decode()
        self.assertIn('HDD-25-1', html)
        self.assertIn('HDD-35-1', html)

    def test_sold_and_faulty_are_also_scoped_by_size(self):
        InventoryTransaction.objects.create(product=self.p25, transaction_type='OUT', store_location='WH1', stock_status='SALE')
        InventoryTransaction.objects.create(product=self.p35, transaction_type='OUT', store_location='WH1', stock_status='SALE')
        sold25 = self.client.get(reverse('inventory_sold', args=['harddisk_25']), {'status': ''}).content.decode()
        self.assertIn('HDD-25-1', sold25)
        self.assertNotIn('HDD-35-1', sold25)

    def test_dashboard_cards_split_by_size(self):
        page = self.client.get(reverse('dashboard'))
        self.assertEqual(page.status_code, 200)
        detail25 = self.client.get(reverse('dashboard_card_detail', args=['harddisk_25'])).json()
        detail35 = self.client.get(reverse('dashboard_card_detail', args=['harddisk_35'])).json()
        self.assertEqual(detail25['total'], 1)
        self.assertEqual(detail35['total'], 1)
        self.assertEqual(detail25['list_url'], reverse('harddisk_25_list'))


@override_settings(EMAIL_BACKEND=LOCMEM)
class HardDiskSizeImportTests(TestCase):
    """The Hard Disk 2.5"/3.5" imports force size like the spare
    sub-category imports force category — the sheet has no Size(2.5/3.5)
    column, so the import option decides it."""

    def setUp(self):
        override = override_settings(MEDIA_ROOT=tempfile.mkdtemp())
        override.enable()
        self.addCleanup(override.disable)

    def test_stock_in_forces_the_chosen_size_no_size_column_needed(self):
        from apps.categories.models import HardDisk
        headers = list(HEADER_MAPS['harddisk_25'])
        self.assertNotIn('Size(2.5/3.5)', headers)
        job = _run_import('harddisk_25', _xlsx_upload(headers, [
            _row(headers, Brand='SEAGATE', **{'Serial No': 'HDD25-SN-1', 'Barcode': 'HDD25-BC-1'}),
        ]))
        self.assertEqual((job.success_count, job.error_count), (1, 0), job.errors)
        self.assertEqual(HardDisk.objects.get(barcode='HDD25-BC-1').size, '2.5')

        job2 = _run_import('harddisk_35', _xlsx_upload(headers, [
            _row(headers, Brand='SEAGATE', **{'Serial No': 'HDD35-SN-1', 'Barcode': 'HDD35-BC-1'}),
        ]))
        self.assertEqual((job2.success_count, job2.error_count), (1, 0), job2.errors)
        self.assertEqual(HardDisk.objects.get(barcode='HDD35-BC-1').size, '3.5')

    def test_import_page_lists_both_sizes_and_their_stock_out_variant(self):
        for key, label in [('harddisk_25', '2.5" Hard Disk'), ('harddisk_35', '3.5" Hard Disk')]:
            self.assertEqual(IMPORT_LABELS[key], label)
            self.assertIn(f'{key}_stock_out', IMPORT_LABELS)


@override_settings(EMAIL_BACKEND=LOCMEM)
class ServerGroupImportTests(TestCase):
    def setUp(self):
        override = override_settings(MEDIA_ROOT=tempfile.mkdtemp())
        override.enable()
        self.addCleanup(override.disable)

    def _rows(self, headers, tag, machine_type, model, spares):
        return [_row(headers, **{'Machine Type': machine_type, 'System Service Tag No': tag, 'Model': model,
                                 'Spares Type': st, 'Serial No': f'{tag}-{i}', 'QTY': 1})
                for i, st in enumerate(spares)]

    def test_group_import_forces_group_even_when_machine_type_is_ambiguous(self):
        from apps.servers.models import Server
        headers = list(HEADER_MAPS['server_sun_servers'])
        job = _run_import('server_sun_servers', _xlsx_upload(headers, self._rows(
            headers, 'SUNTAG1', 'RACK SERVER', 'Generic Model', ['CABINET', 'MOTHER BOARD'])))
        self.assertEqual(job.error_count, 0, job.errors)
        self.assertEqual(Server.objects.get(service_tag='SUNTAG1').group, 'sun_servers')

    def test_generic_server_import_infers_group(self):
        from apps.servers.models import Server
        headers = list(HEADER_MAPS['server'])
        job = _run_import('server', _xlsx_upload(headers, self._rows(
            headers, 'CSC1', 'CHASSIS', 'CISCO UCS 5108', ['CABINET']) + self._rows(
            headers, 'SW1', 'SWITCH', 'CISCO 2960', ['CABINET'])))
        self.assertEqual(job.error_count, 0, job.errors)
        self.assertEqual(Server.objects.get(service_tag='CSC1').group, 'cisco_chassis')
        self.assertEqual(Server.objects.get(service_tag='SW1').group, 'networking_switch')

    def test_import_page_lists_every_group(self):
        from apps.servers.groups import SERVER_GROUPS
        for slug, cfg in SERVER_GROUPS.items():
            self.assertEqual(IMPORT_LABELS[f'server_{slug}'], cfg['label'])
            self.assertIn(f'server_{slug}_stock_out', IMPORT_LABELS)


@override_settings(EMAIL_BACKEND=LOCMEM)
class MissingServiceTagImportTests(TestCase):
    """A server row with no System Service Tag No is still stored: its rows
    are grouped by Machine no and the machine is flagged as tag-missing."""

    def setUp(self):
        override = override_settings(MEDIA_ROOT=tempfile.mkdtemp())
        override.enable()
        self.addCleanup(override.disable)
        self.user = User.objects.create_superuser(username='notag', password='pass12345', email='n@example.com')
        UserProfile.objects.create(user=self.user, role='ADMIN')
        self.client.force_login(self.user)

    def _row(self, headers, machine_no, spare, serial, tag=''):
        return _row(headers, **{'Machine Type': 'CHASSIS', 'Machine no': machine_no, 'System Service Tag No': tag,
                                'Model': 'CISCO UCS 5108', 'Spares Type': spare, 'Serial No': serial, 'QTY': 1})

    def test_rows_without_tag_are_stored_and_grouped_by_machine_no(self):
        from apps.servers.models import Server
        headers = list(HEADER_MAPS['server_cisco_chassis'])
        job = _run_import('server_cisco_chassis', _xlsx_upload(headers, [
            self._row(headers, 'MUM CIS CHA 031', 'CABINET', 'NT-1'),
            self._row(headers, 'MUM CIS CHA 031', 'POWER SUPPLY', 'NT-2'),
            self._row(headers, 'MUM CIS CHA 032', 'CABINET', 'NT-3'),
            self._row(headers, '', 'CABINET', 'NT-4'),  # no tag and no machine no -> still an error
        ]))
        self.assertEqual((job.success_count, job.error_count), (3, 1), job.errors)
        self.assertIn('Machine no', job.errors[0]['error'])
        servers = Server.objects.filter(service_tag_missing=True).order_by('machine_no')
        self.assertEqual([s.machine_no for s in servers], ['MUM CIS CHA 031', 'MUM CIS CHA 032'])
        self.assertEqual(servers[0].components.count(), 2)

        html = self.client.get(reverse('server_group_list', args=['cisco_chassis'])).content.decode()
        self.assertIn('title="System Service Tag No is missing"', html)
        self.assertNotIn('NOTAG-MUM CIS CHA 031</code>', html)


class UniversalSearchInStockOnlyTests(TestCase):
    """Universal search lists only in-stock items, flags faulty / damaged ones,
    and a stocked-out item can never be stocked out a second time."""

    def setUp(self):
        from apps.categories.models import Spare
        self.user = User.objects.create_user(username='us-admin', password='pass12345')
        UserProfile.objects.create(user=self.user, role='ADMIN')
        self.client.force_login(self.user)
        cat = SpareCategory.objects.get_or_create(name='FRONT BEZEL')[0]
        self.items = {}
        for code, status in (('LIVEONE', 'LIVE'), ('FAULTYONE', 'FAULTY'), ('DAMAGEDONE', 'DAMAGED')):
            product = Product.objects.create(category=cat, serial_no=f'USRCH-{code}', name=code)
            Spare.objects.create(product=product, barcode=f'USRCH-BC-{code}')
            InventoryTransaction.objects.create(product=product, transaction_type='IN', store_location='WH1', stock_status=status)
            self.items[code] = product

    def _results(self):
        data = self.client.get(reverse('universal_search'), {'q': 'USRCH'}).json()
        return {r['product_id']: r for r in data['results']}

    def test_stocked_out_item_disappears_and_faulty_damaged_carry_status(self):
        results = self._results()
        self.assertEqual(results[self.items['LIVEONE'].id]['status'], 'LIVE')
        self.assertEqual(results[self.items['FAULTYONE'].id]['status'], 'FAULTY')
        self.assertEqual(results[self.items['DAMAGEDONE'].id]['status'], 'DAMAGED')

        res = self.client.post(reverse('stock_out'), {'product_id': self.items['LIVEONE'].id, 'stock_status': 'SALE'})
        self.assertTrue(res.json()['success'])
        self.assertNotIn(self.items['LIVEONE'].id, self._results())

    def test_second_stock_out_is_rejected(self):
        url = reverse('stock_out')
        pid = self.items['LIVEONE'].id
        self.assertTrue(self.client.post(url, {'product_id': pid, 'stock_status': 'SALE'}).json()['success'])
        again = self.client.post(url, {'product_id': pid, 'stock_status': 'SALE'}).json()
        self.assertFalse(again['success'])
        self.assertIn('already stocked out', again['error'])
        self.assertEqual(InventoryTransaction.objects.filter(product_id=pid, transaction_type='OUT').count(), 1)

    def test_stocked_out_server_is_hidden(self):
        server_cat = SpareCategory.objects.get_or_create(name='SERVER')[0]
        server_product = Product.objects.create(category=server_cat, serial_no='USRCH-SRV', name='Server')
        Server.objects.create(product=server_product, service_tag='USRCH-SRV', machine_no='M1', group='rack_server')
        InventoryTransaction.objects.create(product=server_product, transaction_type='IN', store_location='WH1', stock_status='LIVE')
        self.assertIn(server_product.id, self._results())
        InventoryTransaction.objects.create(product=server_product, transaction_type='OUT', store_location='WH1', stock_status='SALE')
        self.assertNotIn(server_product.id, self._results())


class ReadOnlyRoleTests(TestCase):
    def _login(self, role):
        user = User.objects.create_user(username=f'ro-{role.lower()}', password='pass12345')
        UserProfile.objects.create(user=user, role=role)
        self.client.force_login(user)
        return user

    def test_anonymous_must_log_in_for_live_lists_and_search(self):
        for name, args in (('spare_list', []), ('card_list', []), ('server_list', []),
                           ('server_group_list', ['rack_server']), ('server_empty_list', []),
                           ('spare_subcategory_list', ['spare_cable']), ('controller_list', [])):
            res = self.client.get(reverse(name, args=args))
            self.assertEqual(res.status_code, 302, name)
            self.assertIn(reverse('home'), res['Location'])
        self.assertEqual(self.client.get(reverse('universal_search'), {'q': 'abc'}).status_code, 302)
        self.assertNotIn('View without login', self.client.get(reverse('home')).content.decode())

    def test_readonly_live_sees_live_lists_only_and_cannot_act(self):
        self._login('READONLY_LIVE')
        self.assertEqual(self.client.get(reverse('card_list')).status_code, 200)
        self.assertEqual(self.client.get(reverse('server_group_list', args=['rack_server'])).status_code, 200)
        self.assertEqual(self.client.get(reverse('universal_search'), {'q': 'abc'}).status_code, 200)
        self.assertEqual(self.client.get(reverse('inventory_sold', args=['card'])).status_code, 403)
        self.assertEqual(self.client.get(reverse('server_out_list')).status_code, 403)
        self.assertEqual(self.client.post(reverse('stock_out'), {'product_id': 1}).status_code, 403)
        self.assertEqual(self.client.get(reverse('inventory_import')).status_code, 403)
        page = self.client.get(reverse('card_list')).content.decode()
        for flag in ('canStockOut', 'canMap', 'canAudit', 'canFreeze', 'canStatusUpdate'):
            self.assertIn(f'const {flag} = false;', page)
        self.assertIn('id="universalSearchInput"', page)
        self.assertNotIn(reverse('inventory_sold', args=['card']), page)

    def test_readonly_out_sees_out_lists_only_and_cannot_act(self):
        self._login('READONLY_OUT')
        self.assertEqual(self.client.get(reverse('card_list')).status_code, 403)
        self.assertEqual(self.client.get(reverse('server_list')).status_code, 403)
        self.assertEqual(self.client.get(reverse('universal_search'), {'q': 'abc'}).status_code, 403)
        self.assertEqual(self.client.get(reverse('inventory_sold', args=['card'])).status_code, 200)
        self.assertEqual(self.client.get(reverse('inventory_faulty', args=['card'])).status_code, 200)
        self.assertEqual(self.client.get(reverse('server_group_out_list', args=['rack_server'])).status_code, 200)
        self.assertEqual(self.client.get(reverse('stock_out_status_list', args=['RENT'])).status_code, 200)
        self.assertEqual(self.client.post(reverse('stock_out'), {'product_id': 1}).status_code, 403)
        page = self.client.get(reverse('dashboard')).content.decode()
        self.assertNotIn('href="' + reverse('card_list') + '"', page)
        self.assertNotIn('id="universalSearchInput"', page)
        self.assertIn(reverse('inventory_sold', args=['card']), page)

    def test_existing_roles_keep_live_access_by_default(self):
        for role in ('ADMIN', 'STOCK_IN', 'STOCK_OUT', 'AUDIT'):
            user = User.objects.create_user(username=f'def-{role}', password='x')
            UserProfile.objects.create(user=user, role=role)
            self.assertTrue(has_permission(user, 'view_live'), role)


class RoleResetTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(username='reset-admin', password='pass12345')
        UserProfile.objects.create(user=self.admin, role='ADMIN')
        self.client.force_login(self.admin)

    def test_reset_to_default_removes_customisation(self):
        RolePermission.objects.create(role='STOCK_IN', permissions=['user_management'])
        res = self.client.post(reverse('role_permission_settings'), {'role': 'STOCK_IN', 'action': 'reset'})
        self.assertRedirects(res, reverse('role_permission_settings'))
        self.assertFalse(RolePermission.objects.filter(role='STOCK_IN').exists())
        user = User.objects.create_user(username='reset-stock-in', password='x')
        UserProfile.objects.create(user=user, role='STOCK_IN')
        self.assertTrue(has_permission(user, 'stock_in'))
        self.assertFalse(has_permission(user, 'user_management'))

    def test_settings_page_lists_new_roles_and_reset_button(self):
        RolePermission.objects.create(role='AUDIT', permissions=['audit'])
        html = self.client.get(reverse('role_permission_settings')).content.decode()
        self.assertIn('Read-only: Live Stock', html)
        self.assertIn('Read-only: Out Stock', html)
        self.assertIn('Reset to Default', html)
        self.assertIn('Read-only: view live (in-stock) lists', html)

    def test_reset_of_admin_restores_full_access(self):
        RolePermission.objects.create(role='ADMIN', permissions=['user_management'])
        self.assertEqual(self.client.get(reverse('card_list')).status_code, 403)
        self.client.post(reverse('role_permission_settings'), {'role': 'ADMIN', 'action': 'reset'})
        self.assertEqual(self.client.get(reverse('card_list')).status_code, 200)


def _barcoded_item(code, status='LIVE', category='FRONT BEZEL'):
    from apps.categories.models import Spare
    cat = SpareCategory.objects.get_or_create(name=category)[0]
    product = Product.objects.create(category=cat, serial_no=f'SN-{code}', name=code)
    Spare.objects.create(product=product, barcode=code)
    InventoryTransaction.objects.create(product=product, transaction_type='IN', store_location='WH1', stock_status=status)
    return product


class TodayOnlyDateTests(TestCase):
    """Entry dates are always today; only a rental's expected return date may
    be in the future (never in the past)."""

    def setUp(self):
        self.user = User.objects.create_user(username='date-admin', password='pass12345')
        UserProfile.objects.create(user=self.user, role='ADMIN')
        self.client.force_login(self.user)
        from django.utils import timezone
        self.today = timezone.localdate()

    def test_back_or_future_stock_out_date_is_ignored(self):
        for code, sent in (('DT-BACK', '2020-01-01'), ('DT-FUT', '2099-01-01')):
            product = _barcoded_item(code)
            res = self.client.post(reverse('stock_out'), {'product_id': product.id, 'stock_status': 'SALE', 'stock_out_date': sent})
            self.assertTrue(res.json()['success'])
            out = product.transactions.get(transaction_type='OUT')
            self.assertEqual(out.stock_out_date, self.today)

    def test_rental_expected_return_future_ok_past_rejected(self):
        from datetime import timedelta
        from apps.inventory.models import RentalRecord
        past = _barcoded_item('DT-RENT-PAST')
        res = self.client.post(reverse('stock_out'), {
            'product_id': past.id, 'stock_status': 'RENT',
            'expected_return_date': (self.today - timedelta(days=1)).isoformat()})
        self.assertFalse(res.json()['success'])
        self.assertIn('past', res.json()['error'])
        self.assertFalse(past.transactions.filter(transaction_type='OUT').exists())

        future = _barcoded_item('DT-RENT-FUT')
        when = self.today + timedelta(days=30)
        res = self.client.post(reverse('stock_out'), {
            'product_id': future.id, 'stock_status': 'RENT', 'expected_return_date': when.isoformat()})
        self.assertTrue(res.json()['success'])
        self.assertEqual(RentalRecord.objects.get(product=future).expected_return_date, when)

    def test_audit_and_sales_return_use_today(self):
        product = _barcoded_item('DT-AUDIT')
        self.client.post(reverse('audit_spare'), {'product_id': product.id, 'audited_on': '2020-05-05', 'audit_result': 'FOUND'})
        self.assertEqual(product.transactions.get(transaction_type='AUDIT').audited_on, self.today)

        self.client.post(reverse('stock_out'), {'product_id': product.id, 'stock_status': 'SALE'})
        res = self.client.post(reverse('sales_return'), {'product_id': product.id, 'reason': 'NORMAL', 'returned_on': '2020-05-05'})
        self.assertTrue(res.json()['success'])
        from apps.inventory.models import SalesReturn
        self.assertEqual(SalesReturn.objects.get(product=product).returned_on, self.today)

    def test_date_inputs_are_marked_today_only(self):
        html = self.client.get(reverse('card_list')).content.decode()
        self.assertIn('id="stockOutDate" class="today-only', html)
        self.assertIn('id="stockOutReturnDate" class="future-only', html)
        self.assertIn('function todayLocal()', html)


class CustomUserTypeTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(username='type-admin', password='pass12345')
        UserProfile.objects.create(user=self.admin, role='ADMIN')
        self.client.force_login(self.admin)
        self.url = reverse('role_permission_settings')

    def _add(self, label, copy_from=''):
        return self.client.post(self.url, {'action': 'add_role', 'label': label, 'copy_from': copy_from})

    def test_add_user_type_assign_user_and_permissions_apply(self):
        self._add('Store Manager', copy_from='READONLY_LIVE')
        row = RolePermission.objects.get(label='Store Manager')
        self.assertTrue(row.is_custom)
        self.assertEqual(row.role, 'STORE_MANAGER')
        self.assertEqual(row.permissions, ['view_live'])

        self.assertIn('Store Manager', self.client.get(reverse('user_create')).content.decode())
        res = self.client.post(reverse('user_create'), {'username': 'mgr', 'password': 'x12345678', 'role': 'STORE_MANAGER'})
        self.assertRedirects(res, reverse('user_list'))
        mgr = User.objects.get(username='mgr')
        self.assertEqual(mgr.profile.role, 'STORE_MANAGER')
        self.assertEqual(mgr.profile.get_role_display(), 'Store Manager')
        self.assertTrue(has_permission(mgr, 'view_live'))
        self.assertFalse(has_permission(mgr, 'stock_out'))
        self.assertIn('Store Manager', self.client.get(reverse('user_list')).content.decode())

        self.client.post(self.url, {'role': 'STORE_MANAGER', 'view_live': 'on', 'stock_out': 'on'})
        self.assertTrue(has_permission(mgr, 'stock_out'))

    def test_duplicate_or_blank_name_rejected(self):
        self._add('Store Manager')
        self._add('store manager')
        self._add('Admin')
        self._add('   ')
        self.assertEqual(RolePermission.objects.filter(is_custom=True).count(), 1)

    def test_delete_only_when_unused_and_reset_not_allowed(self):
        self._add('Temp Type')
        user = User.objects.create_user(username='temp-user', password='x')
        UserProfile.objects.create(user=user, role='TEMP_TYPE')
        self.client.post(self.url, {'role': 'TEMP_TYPE', 'action': 'reset'})
        self.assertTrue(RolePermission.objects.filter(role='TEMP_TYPE').exists())
        self.client.post(self.url, {'role': 'TEMP_TYPE', 'action': 'delete_role'})
        self.assertTrue(RolePermission.objects.filter(role='TEMP_TYPE').exists())
        user.profile.role = 'STOCK_IN'
        user.profile.save()
        self.client.post(self.url, {'role': 'TEMP_TYPE', 'action': 'delete_role'})
        self.assertFalse(RolePermission.objects.filter(role='TEMP_TYPE').exists())

    def test_builtin_role_cannot_be_deleted(self):
        RolePermission.objects.create(role='AUDIT', permissions=['audit'])
        self.client.post(self.url, {'role': 'AUDIT', 'action': 'delete_role'})
        self.assertTrue(RolePermission.objects.filter(role='AUDIT').exists())


class BulkExcelUpdateTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='bulk-admin', password='pass12345')
        UserProfile.objects.create(user=self.user, role='ADMIN')
        self.client.force_login(self.user)

    def _xlsx(self, rows):
        book = Workbook()
        for row in rows:
            book.active.append(row)
        stream = BytesIO()
        book.save(stream)
        return SimpleUploadedFile('bulk.xlsx', stream.getvalue())

    def _read(self, kind, rows):
        return self.client.post(reverse('bulk_update_read', args=[kind]), {'file': self._xlsx(rows)}).json()

    def _apply(self, kind, rows, reason=''):
        import json
        return self.client.post(reverse('bulk_update_apply', args=[kind]), json.dumps({'rows': rows, 'reason': reason}),
                                content_type='application/json').json()

    def test_page_and_templates(self):
        self.assertEqual(self.client.get(reverse('bulk_update')).status_code, 200)
        for kind, headers in (('freeze', ['Barcode No', 'Remark']), ('status', ['Barcode No', 'Status', 'Remark'])):
            res = self.client.get(reverse('bulk_update_template', args=[kind]))
            sheet = load_workbook(BytesIO(res.content)).active
            self.assertEqual([c.value for c in sheet[1]], headers)

    def test_bulk_freeze_across_categories(self):
        a = _barcoded_item('BF-1', category='FRONT BEZEL')
        b = _barcoded_item('BF-2', category='CABLE')
        sold = _barcoded_item('BF-3')
        InventoryTransaction.objects.create(product=sold, transaction_type='OUT', store_location='WH1', stock_status='SALE')
        data = self._read('freeze', [['Barcode No', 'Remark'], ['bf-1', 'Customer hold'], ['BF-2', None],
                                     ['BF-3', None], ['NOPE-9', None], ['BF-1', 'again']])
        self.assertTrue(data['success'])
        self.assertEqual([r['barcode'] for r in data['rows']], ['bf-1', 'BF-2', 'BF-3', 'NOPE-9'])
        self.assertIn('repeated', data['errors'][0]['message'])

        results = {r['barcode']: r for r in self._apply('freeze', data['rows'], reason='Audit hold')['results']}
        self.assertTrue(results['bf-1']['ok'])
        self.assertTrue(results['BF-2']['ok'])
        self.assertIn('Stocked out', results['BF-3']['message'])
        self.assertEqual(results['NOPE-9']['message'], 'Barcode not found')
        self.assertEqual(a.freeze_records.get().reason, 'Customer hold')
        self.assertEqual(b.freeze_records.get().reason, 'Audit hold')
        again = self._apply('freeze', [{'row': 2, 'barcode': 'BF-1'}], reason='x')['results'][0]
        self.assertEqual(again['message'], 'Already frozen')

    def test_bulk_freeze_needs_a_reason(self):
        _barcoded_item('BF-NR')
        result = self._apply('freeze', [{'row': 2, 'barcode': 'BF-NR', 'remark': ''}])['results'][0]
        self.assertFalse(result['ok'])
        self.assertIn('Remark is required', result['message'])

    def test_bulk_status_update(self):
        a = _barcoded_item('BS-1')
        b = _barcoded_item('BS-2')
        data = self._read('status', [['Barcode No', 'Status', 'Remark'], ['BS-1', 'Faulty', 'No POST'],
                                     ['BS-2', 'adv replacement', 'x'], ['BS-2', 'DAMAGED', ''],
                                     ['BS-3', 'Damaged', '']])
        self.assertEqual([r['barcode'] for r in data['rows']], ['BS-1'])
        messages = {e['row']: e['message'] for e in data['errors']}
        self.assertIn('not a status', messages[3])
        self.assertIn('repeated', messages[4])
        self.assertIn('Remark is required', messages[5])

        rows = data['rows'] + [{'row': 9, 'barcode': 'BS-2', 'status': 'DAMAGED', 'remark': 'Cracked'}]
        results = self._apply('status', rows)['results']
        self.assertTrue(all(r['ok'] for r in results))
        self.assertEqual(a.transactions.order_by('-id').first().stock_status, 'FAULTY')
        self.assertEqual(b.transactions.order_by('-id').first().stock_status, 'DAMAGED')

    def test_missing_column_is_reported(self):
        data = self._read('status', [['Barcode No', 'Remark'], ['X', 'y']])
        self.assertFalse(data['success'])
        self.assertIn('Status', data['error'])

    def test_permission_required(self):
        viewer = User.objects.create_user(username='bulk-viewer', password='x')
        UserProfile.objects.create(user=viewer, role='READONLY_LIVE')
        self.client.force_login(viewer)
        self.assertEqual(self.client.get(reverse('bulk_update')).status_code, 403)
        self.assertEqual(self.client.post(reverse('bulk_update_read', args=['freeze'])).status_code, 403)
        self.assertEqual(self.client.post(reverse('bulk_update_apply', args=['status']), '{}', content_type='application/json').status_code, 403)


class RolePermissionExportTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user(username='export-admin', password='pass12345', email='a@example.com')
        UserProfile.objects.create(user=self.admin, role='ADMIN')
        viewer = User.objects.create_user(username='export-viewer', password='x')
        UserProfile.objects.create(user=viewer, role='READONLY_OUT')
        RolePermission.objects.create(role='STORE_MANAGER', label='Store Manager', is_custom=True, permissions=['view_live'])
        mgr = User.objects.create_user(username='export-mgr', password='x')
        UserProfile.objects.create(user=mgr, role='STORE_MANAGER')

    def test_export_lists_every_type_permission_and_user(self):
        self.client.force_login(self.admin)
        res = self.client.get(reverse('role_permission_export'))
        self.assertEqual(res.status_code, 200)
        book = load_workbook(BytesIO(res.content))
        self.assertEqual(book.sheetnames[:3], ['Role Permissions', 'User Types', 'Users'])

        matrix = book['Role Permissions']
        header = [c.value for c in matrix[4]]
        for label in ('Admin', 'Stock In User', 'Read-only: Live Stock', 'Read-only: Out Stock', 'Store Manager'):
            self.assertIn(label, header)
        rows = {r[0]: r for r in matrix.iter_rows(min_row=5, values_only=True) if r[0]}
        live_row = rows['Read-only: view live (in-stock) lists and search']
        self.assertEqual(live_row[header.index('Store Manager')], 'Yes')
        self.assertIsNone(live_row[header.index('Read-only: Out Stock')])
        self.assertEqual(rows['Manage users and role settings'][header.index('Admin')], 'Yes')

        types = {r[0]: r for r in book['User Types'].iter_rows(min_row=5, values_only=True) if r[0]}
        self.assertEqual(types['Store Manager'][1], 'Added type')
        self.assertEqual(types['Store Manager'][3], 'export-mgr')

        users = {r[0]: r for r in book['Users'].iter_rows(min_row=5, values_only=True) if r[0]}
        self.assertEqual(users['export-viewer'][3], 'Read-only: Out Stock')
        self.assertEqual(users['export-mgr'][3], 'Store Manager')

    def test_export_needs_user_management(self):
        viewer = User.objects.get(username='export-viewer')
        self.client.force_login(viewer)
        self.assertEqual(self.client.get(reverse('role_permission_export')).status_code, 403)


class DeleteInventoryTests(TestCase):
    """Delete an item; a parent (server / controller) takes everything inside
    it along; a single child can be deleted on its own; the trail keeps a copy."""

    def setUp(self):
        from apps.core.models import ActivityLog
        self.ActivityLog = ActivityLog
        self.user = User.objects.create_user(username='del-admin', password='pass12345')
        UserProfile.objects.create(user=self.user, role='ADMIN')
        self.client.force_login(self.user)

    def _server(self, tag, children):
        cat = SpareCategory.objects.get_or_create(name='SERVER')[0]
        product = Product.objects.create(category=cat, serial_no=tag, name=f'Server {tag}')
        server = Server.objects.create(product=product, service_tag=tag, machine_no=f'M-{tag}', group='rack_server')
        InventoryTransaction.objects.create(product=product, transaction_type='IN', store_location='WH1', stock_status='LIVE')
        from apps.servers.models import ServerComponent
        kids = []
        for code in children:
            child = _barcoded_item(code, category='MOTHERBOARD')
            ServerComponent.objects.create(server=server, product=child, spare_type='MOTHERBOARD', barcode=code)
            kids.append(child)
        return product, server, kids

    def _delete(self, product, reason='Duplicate entry'):
        return self.client.post(reverse('delete_inventory'), {'product_id': product.id, 'reason': reason}).json()

    def test_delete_single_item_keeps_trail(self):
        from apps.categories.models import Spare
        item = _barcoded_item('DEL-ONE')
        res = self._delete(item)
        self.assertTrue(res['success'])
        self.assertEqual(res['deleted'], 1)
        self.assertFalse(Product.objects.filter(id=item.id).exists())
        self.assertFalse(Spare.objects.filter(barcode='DEL-ONE').exists())
        self.assertFalse(InventoryTransaction.objects.filter(product_id=item.id).exists())
        log = self.ActivityLog.objects.get(action='DELETE', entity_id=str(item.id))
        self.assertEqual(log.barcode, 'DEL-ONE')
        self.assertEqual(log.old_values['serial_no'], 'SN-DEL-ONE')
        self.assertEqual(log.old_values['stock_status'], 'LIVE')
        self.assertIn('Duplicate entry', log.remarks)
        self.assertEqual(log.user, self.user)

    def test_deleting_server_deletes_all_components(self):
        product, server, kids = self._server('SRV-DEL', ['MB-1', 'MB-2'])
        preview = self.client.get(reverse('delete_inventory_preview'), {'product_id': product.id}).json()
        self.assertEqual(len(preview['children']), 2)
        res = self._delete(product)
        self.assertEqual(res['deleted'], 3)
        self.assertFalse(Server.objects.filter(id=server.id).exists())
        for kid in kids:
            self.assertFalse(Product.objects.filter(id=kid.id).exists())
            log = self.ActivityLog.objects.get(action='DELETE', entity_id=str(kid.id))
            self.assertEqual(log.old_values['deleted_with_parent']['product_id'], product.id)
            self.assertIn('Deleted with its parent', log.remarks)

    def test_deleting_one_component_keeps_the_server(self):
        from apps.servers.models import ServerComponent
        product, server, kids = self._server('SRV-KEEP', ['MB-A', 'MB-B'])
        res = self._delete(kids[0])
        self.assertEqual(res['deleted'], 1)
        self.assertTrue(Server.objects.filter(id=server.id).exists())
        self.assertEqual(list(ServerComponent.objects.filter(server=server).values_list('product_id', flat=True)), [kids[1].id])

    def test_deleting_controller_deletes_its_spares(self):
        from apps.categories.models import Controller, Spare
        cat = SpareCategory.objects.get_or_create(name='CONTROLLER')[0]
        ctrl_product = Product.objects.create(category=cat, serial_no='CTRL-DEL', name='Controller')
        controller = Controller.objects.create(product=ctrl_product, barcode='CTRL-DEL-BC')
        InventoryTransaction.objects.create(product=ctrl_product, transaction_type='IN', store_location='WH1', stock_status='LIVE')
        spare_product = _barcoded_item('CTRL-CHILD')
        Spare.objects.filter(product=spare_product).update(controller=controller)
        res = self._delete(ctrl_product)
        self.assertEqual(res['deleted'], 2)
        self.assertFalse(Product.objects.filter(id__in=[ctrl_product.id, spare_product.id]).exists())

    def test_nested_server_controller_spare(self):
        from apps.categories.models import Controller, Spare
        from apps.servers.models import ServerComponent
        product, server, _ = self._server('SRV-NEST', [])
        cat = SpareCategory.objects.get_or_create(name='CONTROLLER')[0]
        ctrl_product = Product.objects.create(category=cat, serial_no='CTRL-NEST', name='Controller')
        controller = Controller.objects.create(product=ctrl_product, barcode='CTRL-NEST-BC')
        ServerComponent.objects.create(server=server, product=ctrl_product, spare_type='CONTROLLER')
        spare_product = _barcoded_item('NEST-SPARE')
        Spare.objects.filter(product=spare_product).update(controller=controller)
        self.assertEqual(self._delete(product)['deleted'], 3)

    def test_sold_and_returned_item_can_be_deleted(self):
        item = _barcoded_item('DEL-RET')
        self.client.post(reverse('stock_out'), {'product_id': item.id, 'stock_status': 'SALE'})
        self.client.post(reverse('sales_return'), {'product_id': item.id, 'reason': 'NORMAL'})
        self.assertTrue(item.sales_returns.exists())
        self.assertTrue(self._delete(item)['success'])
        self.assertFalse(Product.objects.filter(id=item.id).exists())

    def test_pending_transfer_blocks_delete(self):
        from apps.inventory.models import TransferRequest, TransferRequestItem
        item = _barcoded_item('DEL-TRF')
        req = TransferRequest.objects.create(requested_by=self.user)
        TransferRequestItem.objects.create(request=req, product=item)
        res = self._delete(item)
        self.assertFalse(res['success'])
        self.assertIn('transfer', res['error'])
        self.assertTrue(Product.objects.filter(id=item.id).exists())

    def test_reason_required(self):
        item = _barcoded_item('DEL-NOREASON')
        res = self._delete(item, reason='  ')
        self.assertFalse(res['success'])
        self.assertTrue(Product.objects.filter(id=item.id).exists())

    def test_permission_from_role_settings(self):
        item = _barcoded_item('DEL-PERM')
        clerk = User.objects.create_user(username='del-clerk', password='x')
        UserProfile.objects.create(user=clerk, role='STOCK_IN')
        self.client.force_login(clerk)
        self.assertEqual(self.client.post(reverse('delete_inventory'), {'product_id': item.id, 'reason': 'x'}).status_code, 403)
        self.assertIn('const canDeleteInventory = false;', self.client.get(reverse('card_list')).content.decode())

        RolePermission.objects.create(role='STOCK_IN', permissions=['stock_in', 'view_live', 'delete_inventory'])
        self.assertIn('const canDeleteInventory = true;', self.client.get(reverse('card_list')).content.decode())
        self.assertTrue(self._delete(item)['success'])

    def test_admin_has_delete_by_default_and_option_in_role_settings(self):
        self.assertTrue(has_permission(self.user, 'delete_inventory'))
        html = self.client.get(reverse('role_permission_settings')).content.decode()
        self.assertIn('name="delete_inventory"', html)
        self.assertIn('id="deleteInventoryModal"', self.client.get(reverse('card_list')).content.decode())


class LtoSubcategoryTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='lto-admin', password='pass12345')
        UserProfile.objects.create(user=self.user, role='ADMIN')
        self.client.force_login(self.user)
        for code, cat in (('MLTOA000085', 'LTO'), ('TAPE-1', 'TAPE DRIVE'), ('BEZEL-1', 'FRONT BEZEL')):
            _barcoded_item(code, category=cat)

    def test_lto_has_its_own_list_and_leaves_miscellaneous(self):
        lto = self.client.get(reverse('spare_subcategory_list', args=['spare_lto'])).content.decode()
        self.assertIn('MLTOA000085', lto)
        self.assertIn('TAPE-1', lto)
        self.assertNotIn('BEZEL-1', lto)
        misc = self.client.get(reverse('spare_subcategory_list', args=['spare_miscellaneous'])).content.decode()
        self.assertNotIn('MLTOA000085', misc)
        self.assertIn('BEZEL-1', misc)

    def test_lto_import_nav_dashboard_and_sold_pages(self):
        from apps.core.importers import IMPORT_LABELS
        self.assertEqual(IMPORT_LABELS['spare_lto'], 'LTO')
        self.assertIn('spare_lto_stock_out', IMPORT_LABELS)
        self.assertEqual(self.client.get(reverse('inventory_import_template', args=['spare_lto'])).status_code, 200)
        page = self.client.get(reverse('dashboard')).content.decode()
        self.assertIn(reverse('spare_subcategory_list', args=['spare_lto']), page)
        self.assertEqual(self.client.get(reverse('inventory_sold', args=['spare_lto'])).status_code, 200)
        self.assertEqual(self.client.get(reverse('inventory_faulty', args=['spare_lto'])).status_code, 200)
        self.assertEqual(self.client.get(reverse('dashboard_card_detail', args=['spare_lto'])).json()['in_stock'], 2)


class StockOutRegisterTests(TestCase):
    """Auditor page: every stock out for a date / range, with client + invoice,
    filterable by status / store / text, exportable to a pivot-ready Excel."""

    def setUp(self):
        from datetime import timedelta
        from django.utils import timezone
        self.today = timezone.localdate()
        self.yesterday = self.today - timedelta(days=1)
        self.auditor = User.objects.create_user(username='reg-auditor', password='pass12345')
        UserProfile.objects.create(user=self.auditor, role='AUDIT')
        self.client.force_login(self.auditor)
        self.url = reverse('stock_out_register')

        def out(code, status, client, invoice, day, store='WH1'):
            product = _barcoded_item(code)
            return InventoryTransaction.objects.create(
                product=product, transaction_type='OUT', store_location=store, stock_status=status,
                stock_out_date=day, client_name=client, invoice_no=invoice, olf_dc_number=f'DC-{code}')
        self.sale = out('REG-SALE', 'SALE', 'Acme Corp', 'INV-100', self.today)
        self.rent = out('REG-RENT', 'RENT', 'Beta Ltd', 'INV-200', self.today, store='WH2')
        self.scrap = out('REG-SCRAP', 'SCRAP', '', '', self.yesterday)
        # Sold yesterday, already back in stock today.
        self.returned = out('REG-BACK', 'SALE', 'Gamma', 'INV-300', self.yesterday)
        InventoryTransaction.objects.create(product=self.returned.product, transaction_type='IN', store_location='WH1', stock_status='LIVE')

    def _rows(self, **params):
        res = self.client.get(self.url, params)
        self.assertEqual(res.status_code, 200)
        return {r['barcode']: r for r in res.context['rows']}

    def test_one_day_defaults_to_today(self):
        rows = self._rows()
        self.assertEqual(set(rows), {'REG-SALE', 'REG-RENT'})
        sale = rows['REG-SALE']
        self.assertEqual((sale['client'], sale['invoice'], sale['olf_dc'], sale['status']), ('Acme Corp', 'INV-100', 'DC-REG-SALE', 'SALE'))
        self.assertEqual(sale['current_state'], 'Still out')
        self.assertEqual(set(self._rows(date=str(self.yesterday))), {'REG-SCRAP', 'REG-BACK'})

    def test_date_range_status_store_and_search(self):
        rng = {'mode': 'range', 'date_from': str(self.yesterday), 'date_to': str(self.today)}
        self.assertEqual(len(self._rows(**rng)), 4)
        self.assertEqual(set(self._rows(**rng, status='SALE')), {'REG-SALE', 'REG-BACK'})
        self.assertEqual(set(self._rows(**rng, store='WH2')), {'REG-RENT'})
        self.assertEqual(set(self._rows(**rng, q='inv-300')), {'REG-BACK'})
        self.assertEqual(set(self._rows(**rng, q='REG-SCRAP')), {'REG-SCRAP'})
        # Reversed range is swapped, not empty.
        self.assertEqual(len(self._rows(mode='range', date_from=str(self.today), date_to=str(self.yesterday))), 4)

    def test_returned_item_shows_current_state_and_counts(self):
        rows = self._rows(date=str(self.yesterday))
        self.assertTrue(rows['REG-BACK']['current_state'].startswith('Back in stock (LIVE)'))
        res = self.client.get(self.url, {'mode': 'range', 'date_from': str(self.yesterday), 'date_to': str(self.today)})
        counts = {k: n for k, _, n in res.context['status_counts']}
        self.assertEqual(counts, {'SALE': 2, 'RENT': 1, 'SCRAP': 1})
        self.assertEqual(res.context['unique_invoices'], 3)

    def test_old_rows_without_stock_out_date_use_entry_date(self):
        product = _barcoded_item('REG-NODATE')
        InventoryTransaction.objects.create(product=product, transaction_type='OUT', store_location='WH1', stock_status='SALE', client_name='Legacy')
        self.assertIn('REG-NODATE', self._rows())

    def test_parts_inside_a_server_can_be_hidden(self):
        from apps.servers.models import ServerComponent
        cat = SpareCategory.objects.get_or_create(name='SERVER')[0]
        server_product = Product.objects.create(category=cat, serial_no='REG-SRV', name='Server')
        server = Server.objects.create(product=server_product, service_tag='REG-SRV', machine_no='M1', group='rack_server', barcode='REG-SRV-BC')
        part = _barcoded_item('REG-PART', category='MOTHERBOARD')
        ServerComponent.objects.create(server=server, product=part, spare_type='MOTHERBOARD', barcode='REG-PART')
        for p in (server_product, part):
            InventoryTransaction.objects.create(product=p, transaction_type='OUT', store_location='WH1', stock_status='SALE',
                                                stock_out_date=self.today, client_name='Acme Corp', invoice_no='INV-400')
        rows = self._rows()
        self.assertIn('REG-PART', rows)
        self.assertIn('Server:', rows['REG-PART']['installed_in'])
        hidden = self._rows(main_only='1')
        self.assertNotIn('REG-PART', hidden)
        self.assertIn('REG-SRV-BC', hidden)

    def test_excel_export_is_pivot_ready(self):
        from datetime import date as date_cls, datetime as datetime_cls
        res = self.client.get(reverse('stock_out_register_export'),
                              {'mode': 'range', 'date_from': str(self.yesterday), 'date_to': str(self.today), 'status': 'SALE'})
        self.assertEqual(res.status_code, 200)
        self.assertIn(f'stock-out-register_{self.yesterday}_to_{self.today}.xlsx', res['Content-Disposition'])
        book = load_workbook(BytesIO(res.content))
        sheet = book['Stock Out Register']
        header = [c.value for c in sheet[1]]
        self.assertEqual(header[:3], ['Stock Out Date', 'Status', 'Category'])
        for col in ('Client / Given To', 'Invoice No', 'OLF / DC No', 'Barcode No', 'Current State'):
            self.assertIn(col, header)
        data = [dict(zip(header, [c.value for c in row])) for row in sheet.iter_rows(min_row=2)]
        self.assertEqual({d['Barcode No'] for d in data}, {'REG-SALE', 'REG-BACK'})
        self.assertIsInstance(data[0]['Stock Out Date'], (date_cls, datetime_cls))
        self.assertEqual(sheet.auto_filter.ref, f'A1:R{len(data) + 1}')
        self.assertEqual(sheet.freeze_panes, 'A2')
        filters = {r[0]: r[1] for r in book['Filters'].iter_rows(values_only=True) if r and len(r) > 1}
        self.assertEqual(filters['Status'], 'Sale')
        self.assertEqual(filters['Rows'], 2)

    def test_who_can_open_it(self):
        self.assertIn(reverse('stock_out_register'), self.client.get(reverse('dashboard')).content.decode())
        for role, code in (('READONLY_OUT', 200), ('STOCK_IN', 403), ('READONLY_LIVE', 403)):
            user = User.objects.create_user(username=f'reg-{role.lower()}', password='x')
            UserProfile.objects.create(user=user, role=role)
            self.client.force_login(user)
            self.assertEqual(self.client.get(self.url).status_code, code, role)
            self.assertEqual(self.client.get(reverse('stock_out_register_export')).status_code, code, role)


def _harddisk(barcode, size='2.5', **fields):
    from apps.categories.models import HardDisk
    cat = SpareCategory.objects.get_or_create(name='HARD DISK')[0]
    product = Product.objects.create(category=cat, serial_no=f'SN-{barcode}', name=f'HDD {barcode}')
    disk = HardDisk.objects.create(product=product, barcode=barcode, size=size, **fields)
    InventoryTransaction.objects.create(product=product, transaction_type='IN', store_location='WH1', stock_status='LIVE')
    return disk


class HardDiskAllFieldsTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='hd-admin', password='pass12345')
        UserProfile.objects.create(user=self.user, role='ADMIN')
        self.client.force_login(self.user)

    def test_list_shows_every_excel_column(self):
        _harddisk('HD-COLS', alt_fru_1='FRU-ONE', alt_fru_2='FRU-TWO', alt_fru_3='FRU-THREE',
                  retail_part_no='RETAIL-9', spare_part_tray='TRAY-PN-7', gpn_code='GPN-55')
        html = self.client.get(reverse('harddisk_25_list')).content.decode()
        for heading in ('Alt FRU 1', 'Alt FRU 2', 'Alt FRU 3', 'Retail Part No', 'Spare Part No-Tray', 'GPN Code'):
            self.assertIn(f'<th>{heading}</th>', html)
        for value in ('FRU-ONE', 'FRU-TWO', 'FRU-THREE', 'RETAIL-9', 'TRAY-PN-7', 'GPN-55'):
            self.assertIn(value, html)

    def test_sold_list_and_export_have_every_column(self):
        from apps.categories.views import HARDDISK_FIELDS, LIST_MODELS
        labels = [label for label, _ in HARDDISK_FIELDS]
        for heading in ('Health', 'GB/S', 'Alt FRU 1', 'GPN Code', 'Brand Serial No', 'OEM Serial No', 'Firmware', 'Reference Location'):
            self.assertIn(heading, labels)
        for kind in ('harddisk', 'harddisk_25', 'harddisk_35'):
            self.assertIs(LIST_MODELS[kind]['fields'], HARDDISK_FIELDS)


class HardDiskReimportFillsMissingTests(TestCase):
    HEADERS = ['Sr No', 'Product', 'Brand', 'OEM', 'Brand Model No', 'OEM Model No', 'Capacity', 'RPM',
               'Interface(Sas/Sata/Fc)', 'Health', 'GB/S', 'Part No', 'Alt Part no',
               'Alt Fru No / Alt Part No (1)', 'Alt Fru No / Alt Part No (2)', 'Alt Fru No / Alt Part No (3)',
               'Retail Part No(Box Pack)', 'Spare Part No-Tray', 'GPN Code', 'Brand Serial no 1', 'Oem Serial no',
               'Serial No', 'Firmware', 'Size(2.5/3.5)', 'Barcode', 'Tray -Barcode', 'Location',
               'Reference Location', 'Remark']

    def setUp(self):
        self.user = User.objects.create_user(username='hd-import', password='pass12345')
        UserProfile.objects.create(user=self.user, role='ADMIN')

    def _row(self, barcode, **over):
        values = dict(zip(self.HEADERS, [1, 'HARD DISK', 'DELL', 'SEAGATE', 'BM-1', 'ST600', '600GB', '10K', 'SAS', 1,
                                          '6GBPS', '0TFDD', 'ALT-1', 'FRU-1', 'FRU-2', None, None, 'TRAY-PN', 'GPN-1',
                                          f'BSN-{barcode}', f'OSN-{barcode}', None, 'DE09', 2.5, barcode, f'T-{barcode}',
                                          'Mwh1/Rack 1', 'MUM DELL ST 1', 'from sheet']))
        values.update(over)
        return values

    def _import(self, key, rows, headers=None):
        headers = headers or self.HEADERS
        book = Workbook()
        book.active.append(headers)
        for row in rows:
            book.active.append([row.get(h) for h in headers])
        stream = BytesIO()
        book.save(stream)
        job = start_import_job(key, SimpleUploadedFile('hd.xlsx', stream.getvalue()), self.user)
        while job.status not in ('DONE', 'FAILED'):
            job = process_import_chunk(job, chunk_size=100, user=self.user)
        return job

    def test_existing_disk_gets_only_its_blank_fields_filled(self):
        disk = _harddisk('HD-OLD', capacity='600GB', location='Mwh1/Rack 9', firmware='')
        transactions_before = InventoryTransaction.objects.filter(product=disk.product).count()
        job = self._import('harddisk_25', [self._row('HD-OLD', **{'Location': 'SHOULD NOT REPLACE'}), self._row('HD-NEW')])
        self.assertEqual((job.success_count, job.updated_count, job.error_count), (2, 1, 0), job.errors)
        disk.refresh_from_db()
        self.assertEqual(disk.location, 'Mwh1/Rack 9')            # already filled -> kept
        self.assertEqual(disk.oem, 'SEAGATE')                     # blank -> filled
        self.assertEqual(disk.alt_fru_1, 'FRU-1')
        self.assertEqual(disk.gpn_code, 'GPN-1')
        self.assertEqual(disk.firmware, 'DE09')
        self.assertEqual(disk.oem_serial_no, 'OSN-HD-OLD')
        self.assertEqual(disk.brand.name, 'DELL')
        self.assertEqual(InventoryTransaction.objects.filter(product=disk.product).count(), transactions_before)
        from apps.categories.models import HardDisk
        self.assertTrue(HardDisk.objects.filter(barcode='HD-NEW', size='2.5').exists())

    def test_older_sheet_headings_are_accepted(self):
        _harddisk('HD-ALIAS')
        headers = [('Brand Serial no' if h == 'Brand Serial no 1' else 'Size' if h == 'Size(2.5/3.5)' else
                    ' Part No' if h == 'Part No' else 'capacity' if h == 'Capacity' else h) for h in self.HEADERS]
        row = {h2: self._row('HD-ALIAS')[h1] for h1, h2 in zip(self.HEADERS, headers)}
        job = self._import('harddisk', [row], headers=headers)
        self.assertEqual((job.status, job.updated_count, job.error_count), ('DONE', 1, 0), job.errors)
        from apps.categories.models import HardDisk
        disk = HardDisk.objects.get(barcode='HD-ALIAS')
        self.assertEqual(disk.brand_serial_no, 'BSN-HD-ALIAS')
        self.assertEqual(disk.capacity, '600GB')
        self.assertEqual(disk.part_no, '0TFDD')

    def test_import_page_shows_existing_updated_count(self):
        self.client.force_login(self.user)
        html = self.client.get(reverse('inventory_import')).content.decode()
        self.assertIn('id="updatedCount"', html)


class SearchEveryColumnTests(TestCase):
    """The search box on list pages looks in every column, word by word."""

    def setUp(self):
        self.user = User.objects.create_user(username='search-all', password='pass12345')
        UserProfile.objects.create(user=self.user, role='ADMIN')
        self.client.force_login(self.user)

    def _found(self, url_name, q, needle, args=(), **params):
        return needle in self.client.get(reverse(url_name, args=args), {'q': q, **params}).content.decode()

    def test_hard_disk_list_searches_every_column(self):
        _harddisk('HD-S1', gpn_code='GPN-ZETA', alt_fru_2='FRU-OMEGA', firmware='FWX9', oem_serial_no='OEMSN-77',
                  capacity='600GB', interface='SAS', reference_location='MUM DELL ST 999')
        _harddisk('HD-S2', capacity='300GB', interface='SATA')
        for q in ('GPN-ZETA', 'fru-omega', 'FWX9', 'OEMSN-77', 'MUM DELL ST 999', '600GB SAS'):
            self.assertTrue(self._found('harddisk_25_list', q, 'HD-S1'), q)
            self.assertFalse(self._found('harddisk_25_list', q, 'HD-S2'), q)

    def test_store_and_status_columns_are_searchable(self):
        from apps.categories.models import Spare
        cat = SpareCategory.objects.get_or_create(name='CABLE')[0]
        product = Product.objects.create(category=cat, serial_no='SN-WH2', name='Cable WH2')
        Spare.objects.create(product=product, barcode='CBL-WH2', specs='FIBRE LC-LC 3M')
        InventoryTransaction.objects.create(product=product, transaction_type='IN', store_location='WH2', stock_status='LIVE')
        url_args = ['spare_cable']
        self.assertTrue(self._found('spare_subcategory_list', 'WH2', 'CBL-WH2', url_args))
        self.assertTrue(self._found('spare_subcategory_list', 'lc-lc', 'CBL-WH2', url_args))
        self.assertFalse(self._found('spare_subcategory_list', 'WH3', 'CBL-WH2', url_args))

    def test_server_list_searches_machine_type_and_remark(self):
        cat = SpareCategory.objects.get_or_create(name='SERVER')[0]
        product = Product.objects.create(category=cat, serial_no='SRCH-SRV', name='Server')
        Server.objects.create(product=product, service_tag='SRCH-SRV', machine_no='MUM X 1', machine_type='RACK SERVER',
                              group='rack_server', remark='needs rail kit', barcode='SRV-BC-1')
        InventoryTransaction.objects.create(product=product, transaction_type='IN', store_location='WH1', stock_status='LIVE')
        # No motherboard in it, so it sits on the Empty tab.
        self.assertTrue(self._found('server_group_empty_list', 'rail kit', 'SRCH-SRV', ['rack_server']))
        self.assertTrue(self._found('server_group_empty_list', 'SRV-BC-1', 'SRCH-SRV', ['rack_server']))
        self.assertTrue(self._found('server_group_empty_list', 'rack server', 'SRCH-SRV', ['rack_server']))
        self.assertFalse(self._found('server_group_empty_list', 'blade', 'SRCH-SRV', ['rack_server']))

    def test_sold_and_stock_out_status_lists_search_barcode_and_client(self):
        disk = _harddisk('HD-SOLD', gpn_code='GPN-SOLD')
        InventoryTransaction.objects.create(product=disk.product, transaction_type='OUT', store_location='WH1',
                                            stock_status='RENT', client_name='Delta Corp', invoice_no='INV-9')
        self.assertTrue(self._found('inventory_sold', 'GPN-SOLD', 'SN-HD-SOLD', ['harddisk_25'], status=''))
        self.assertTrue(self._found('inventory_sold', 'delta corp', 'SN-HD-SOLD', ['harddisk_25'], status=''))
        self.assertFalse(self._found('inventory_sold', 'GPN-OTHER', 'SN-HD-SOLD', ['harddisk_25'], status=''))
        self.assertTrue(self._found('stock_out_status_list', 'HD-SOLD', 'SN-HD-SOLD', ['RENT']))
        self.assertTrue(self._found('stock_out_status_list', 'delta', 'SN-HD-SOLD', ['RENT']))
        self.assertFalse(self._found('stock_out_status_list', 'nobody', 'SN-HD-SOLD', ['RENT']))


class BlankBarcodeImportTests(TestCase):
    """Several rows with no barcode must all import (blank is stored as NULL,
    not as an empty string that collides on the unique barcode column)."""

    def test_rows_without_barcode_do_not_collide(self):
        from apps.categories.models import HardDisk
        user = User.objects.create_user(username='blank-bc', password='x')
        UserProfile.objects.create(user=user, role='ADMIN')
        headers = list(HEADER_MAPS['harddisk_25'].keys())
        book = Workbook()
        book.active.append(headers)
        for serial in ('NOBC-1', 'NOBC-2', 'NOBC-3'):
            book.active.append([serial if h == 'Serial No' else '600GB' if h == 'Capacity' else None for h in headers])
        stream = BytesIO()
        book.save(stream)
        job = start_import_job('harddisk_25', SimpleUploadedFile('nobc.xlsx', stream.getvalue()), user)
        while job.status not in ('DONE', 'FAILED'):
            job = process_import_chunk(job, chunk_size=100, user=user)
        self.assertEqual((job.success_count, job.error_count), (3, 0), job.errors)
        self.assertEqual(HardDisk.objects.filter(product__serial_no__startswith='NOBC-', barcode__isnull=True).count(), 3)


class InHouseAndReturnToVendorTests(TestCase):
    """Two stock-out options with a name instead of client / invoice / DC,
    each with its own list; in-house items can be returned to stock."""

    def setUp(self):
        self.user = User.objects.create_user(username='ih-admin', password='pass12345')
        UserProfile.objects.create(user=self.user, role='ADMIN')
        self.client.force_login(self.user)

    def _out(self, product, status, name, **extra):
        return self.client.post(reverse('stock_out'), {
            'product_id': product.id, 'stock_status': status, 'client_name': name,
            'invoice_no': 'INV-SHOULD-DROP', 'olf_dc_number': 'DC-SHOULD-DROP', **extra}).json()

    def test_in_house_use_records_employee_without_invoice_and_returns_to_stock(self):
        item = _barcoded_item('IH-1')
        res = self._out(item, 'IN_HOUSE', '  Ravi   Kumar ')
        self.assertTrue(res['success'], res)
        out = item.transactions.get(transaction_type='OUT')
        self.assertEqual((out.stock_status, out.client_name, out.invoice_no, out.olf_dc_number), ('IN_HOUSE', 'Ravi Kumar', '', ''))

        html = self.client.get(reverse('stock_out_status_list', args=['IN_HOUSE'])).content.decode()
        self.assertIn('IH-1', html)
        self.assertIn('Given To (Employee)', html)
        self.assertIn('Ravi Kumar', html)
        self.assertNotIn('<th>Invoice</th>', html)
        self.assertIn('sales-return-btn', html)

        back = self.client.post(reverse('sales_return'), {'product_id': item.id, 'reason': 'NORMAL'}).json()
        self.assertTrue(back['success'], back)
        latest = item.transactions.order_by('-created_at', '-id').first()
        self.assertEqual((latest.transaction_type, latest.stock_status), ('IN', 'LIVE'))
        self.assertNotIn('IH-1', self.client.get(reverse('stock_out_status_list', args=['IN_HOUSE'])).content.decode())

    def test_return_to_vendor_has_its_own_list(self):
        item = _barcoded_item('RTV-1')
        self.assertTrue(self._out(item, 'RETURN_TO_VENDOR', 'Acme Supplies')['success'])
        rtv = self.client.get(reverse('stock_out_status_list', args=['RETURN_TO_VENDOR'])).content.decode()
        self.assertIn('RTV-1', rtv)
        self.assertIn('<th>Vendor</th>', rtv)
        self.assertNotIn('RTV-1', self.client.get(reverse('stock_out_status_list', args=['IN_HOUSE'])).content.decode())
        out = item.transactions.get(transaction_type='OUT')
        self.assertEqual((out.invoice_no, out.olf_dc_number), ('', ''))

    def test_name_is_required(self):
        item = _barcoded_item('IH-NONAME')
        for status in ('IN_HOUSE', 'RETURN_TO_VENDOR'):
            res = self._out(item, status, '   ')
            self.assertFalse(res['success'])
        self.assertFalse(item.transactions.filter(transaction_type='OUT').exists())

    def test_works_for_servers_and_their_parts(self):
        from apps.servers.models import ServerComponent
        cat = SpareCategory.objects.get_or_create(name='SERVER')[0]
        product = Product.objects.create(category=cat, serial_no='IH-SRV', name='Server')
        server = Server.objects.create(product=product, service_tag='IH-SRV', machine_no='M1', group='rack_server')
        InventoryTransaction.objects.create(product=product, transaction_type='IN', store_location='WH1', stock_status='LIVE')
        part = _barcoded_item('IH-SRV-MB', category='MOTHERBOARD')
        ServerComponent.objects.create(server=server, product=part, spare_type='MOTHERBOARD')
        self.assertTrue(self._out(product, 'IN_HOUSE', 'Lab Team')['success'])
        self.assertEqual(part.transactions.order_by('-created_at', '-id').first().stock_status, 'IN_HOUSE')

    def test_options_shown_and_not_offered_for_stock_in_or_status_update(self):
        from apps.core.importers import VALID_STOCK_STATUSES
        from apps.inventory.views import UPDATABLE_STATUSES
        html = self.client.get(reverse('card_list')).content.decode()
        self.assertIn('<option value="IN_HOUSE">', html)
        self.assertIn('<option value="RETURN_TO_VENDOR">', html)
        self.assertIn(reverse('stock_out_status_list', args=['IN_HOUSE']), html)
        self.assertIn(reverse('stock_out_status_list', args=['RETURN_TO_VENDOR']), html)
        for status in ('IN_HOUSE', 'RETURN_TO_VENDOR'):
            self.assertNotIn(status, VALID_STOCK_STATUSES)
            self.assertNotIn(status, UPDATABLE_STATUSES)

    def test_stock_out_import_accepts_the_new_statuses(self):
        item = _barcoded_item('IH-IMP')
        rtv = _barcoded_item('RTV-IMP')
        bad = _barcoded_item('IH-IMP-BAD')
        rows = [
            {'barcode': 'IH-IMP', 'stock_status': 'In-House Use', 'client_name': 'Priya', 'invoice_no': 'X'},
            {'barcode': 'RTV-IMP', 'stock_status': 'return to vendor', 'client_name': 'Acme'},
        ]
        from apps.core.importers import import_stock_out_row
        for row in rows:
            import_stock_out_row(row, user=self.user)
        self.assertEqual(item.transactions.get(transaction_type='OUT').stock_status, 'IN_HOUSE')
        self.assertEqual(item.transactions.get(transaction_type='OUT').invoice_no, '')
        self.assertEqual(rtv.transactions.get(transaction_type='OUT').stock_status, 'RETURN_TO_VENDOR')
        with self.assertRaises(ValueError):
            import_stock_out_row({'barcode': 'IH-IMP-BAD', 'stock_status': 'IN_HOUSE', 'client_name': ''}, user=self.user)
        self.assertFalse(bad.transactions.filter(transaction_type='OUT').exists())


class AuditReportBarcodeExportTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='ar-admin', password='pass12345')
        UserProfile.objects.create(user=self.user, role='ADMIN')
        self.client.force_login(self.user)
        self.found = _barcoded_item('AR-BC-1')
        self.missing = _barcoded_item('AR-BC-2')
        for product, result in ((self.found, 'FOUND'), (self.missing, 'NOT_FOUND')):
            self.client.post(reverse('audit_spare'), {'product_id': product.id, 'audit_result': result, 'audit_remark': f'note {result}'})

    def test_list_shows_barcode_and_searches_it(self):
        html = self.client.get(reverse('audit_report')).content.decode()
        self.assertIn('<th>Barcode</th>', html)
        self.assertIn('AR-BC-1', html)
        self.assertIn('AR-BC-2', html)
        self.assertIn(reverse('audit_report_export'), html)
        filtered = self.client.get(reverse('audit_report'), {'q': 'AR-BC-2'}).content.decode()
        self.assertIn('AR-BC-2', filtered)
        self.assertNotIn('AR-BC-1', filtered)

    def test_export_matches_filters(self):
        res = self.client.get(reverse('audit_report_export'), {'result': 'NOT_FOUND'})
        self.assertEqual(res.status_code, 200)
        sheet = load_workbook(BytesIO(res.content))['Audit Report']
        header = [c.value for c in sheet[1]]
        self.assertEqual(header[:6], ['Sr No', 'Audit Date', 'Product', 'Category', 'Serial No', 'Barcode'])
        rows = [dict(zip(header, [c.value for c in r])) for r in sheet.iter_rows(min_row=2)]
        self.assertEqual([r['Barcode'] for r in rows], ['AR-BC-2'])
        self.assertEqual(rows[0]['Result'], 'Not Found')
        self.assertEqual(rows[0]['Remark'], 'note NOT_FOUND')
        all_rows = load_workbook(BytesIO(self.client.get(reverse('audit_report_export')).content))['Audit Report']
        self.assertEqual(all_rows.max_row, 3)

    def test_export_needs_audit_view(self):
        viewer = User.objects.create_user(username='ar-viewer', password='x')
        UserProfile.objects.create(user=viewer, role='READONLY_LIVE')
        self.client.force_login(viewer)
        self.assertEqual(self.client.get(reverse('audit_report_export')).status_code, 403)


class TransferAuditedAndSameStoreTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username='trf-admin', password='pass12345')
        UserProfile.objects.create(user=self.user, role='ADMIN')
        self.client.force_login(self.user)

    def _audit(self, product):
        self.client.post(reverse('audit_spare'), {'product_id': product.id, 'audit_result': 'FOUND'})
        self.assertEqual(product.transactions.order_by('-created_at', '-id').first().transaction_type, 'AUDIT')

    def _xlsx(self, barcodes):
        book = Workbook()
        book.active.append(['Barcode No'])
        for b in barcodes:
            book.active.append([b])
        stream = BytesIO()
        book.save(stream)
        return SimpleUploadedFile('trf.xlsx', stream.getvalue())

    def test_audited_item_can_be_transferred_to_the_same_store(self):
        item = _barcoded_item('TRF-AUD')
        self._audit(item)
        res = self.client.post(reverse('transfer_inventory'), {
            'product_id': item.id, 'destination_warehouse': 'WH1', 'remarks': 'Rack 1 to Rack 9'}).json()
        self.assertTrue(res['success'], res)

    def test_bulk_upload_allows_same_store_and_audited_items(self):
        a = _barcoded_item('TRF-B1')
        b = _barcoded_item('TRF-B2')
        self._audit(b)
        res = self.client.post(reverse('create_transfer_request'), {
            'source_warehouse': 'WH1', 'destination_warehouse': 'WH1', 'remarks': 'reshuffle',
            'file': self._xlsx(['TRF-B1', 'TRF-B2'])}).json()
        self.assertTrue(res['success'], res)
        self.assertEqual(res['accepted'], 2, res)
        html = self.client.get(reverse('transfer_request_page')).content.decode()
        self.assertNotIn('must be different', html)

    def test_stocked_out_item_still_refused(self):
        item = _barcoded_item('TRF-OUT')
        InventoryTransaction.objects.create(product=item, transaction_type='OUT', store_location='WH1', stock_status='SALE')
        res = self.client.post(reverse('transfer_inventory'), {
            'product_id': item.id, 'destination_warehouse': 'WH2', 'remarks': 'x'}).json()
        self.assertFalse(res['success'])
        self.assertIn('stocked out', res['error'])

    def test_receiving_keeps_the_item_status(self):
        from apps.inventory.models import TransferRequestItem
        item = _barcoded_item('TRF-FLT', status='FAULTY')
        self._audit(item)
        res = self.client.post(reverse('transfer_inventory'), {
            'product_id': item.id, 'destination_warehouse': 'WH2', 'remarks': 'to WH2'}).json()
        tr_item = TransferRequestItem.objects.get(product=item)
        got = self.client.post(reverse('receive_transfer_item', args=[res['transfer_request_id'], tr_item.id]),
                               {'destination_location': 'Mwh2/Rack 3'}).json()
        self.assertTrue(got['success'], got)
        latest = item.transactions.order_by('-created_at', '-id').first()
        self.assertEqual((latest.transaction_type, latest.store_location, latest.stock_status), ('IN', 'WH2', 'FAULTY'))


class EmployeeActivityTests(TestCase):
    def setUp(self):
        from datetime import timedelta
        from django.utils import timezone
        self.admin = User.objects.create_user(username='ea-admin', password='pass12345', first_name='Asha', last_name='Admin')
        UserProfile.objects.create(user=self.admin, role='ADMIN')
        self.clerk = User.objects.create_user(username='ea-clerk', password='x')
        UserProfile.objects.create(user=self.clerk, role='STOCK_IN')
        self.client.force_login(self.admin)
        now = timezone.now()
        last_month = (timezone.localdate().replace(day=1) - timedelta(days=1))
        self.last_month = last_month.strftime('%Y-%m')
        a = _barcoded_item('EA-1')
        b = _barcoded_item('EA-2')
        T = InventoryTransaction
        T.objects.filter(product__in=[a, b]).update(performed_by=self.clerk)                       # 2 stock in, this month
        T.objects.create(product=a, transaction_type='OUT', store_location='WH1', stock_status='SALE', performed_by=self.clerk, client_name='Acme')
        T.objects.create(product=b, transaction_type='AUDIT', store_location='WH1', stock_status='LIVE', audited_by=self.clerk)  # auditor only
        old = T.objects.create(product=b, transaction_type='OUT', store_location='WH1', stock_status='RENT', performed_by=self.clerk)
        T.objects.filter(id=old.id).update(created_at=now.replace(day=1) - timedelta(days=3))       # last month
        T.objects.create(product=a, transaction_type='IN', store_location='WH1', stock_status='LIVE')  # no user

    def _row(self, html_ctx, user):
        return next(r for r in html_ctx['staff']['rows'] if r['user'] == user)

    def test_dashboard_counts_this_month_and_previous_month(self):
        res = self.client.get(reverse('dashboard'))
        self.assertContains(res, 'Employee Activity')
        row = self._row(res.context, self.clerk)
        self.assertEqual((row['n_in'], row['n_out'], row['n_audit'], row['total']), (2, 1, 1, 4))
        self.assertEqual(res.context['staff']['unassigned'], 1)
        self.assertEqual(self._row(res.context, self.admin)['total'], 0)
        prev = self.client.get(reverse('dashboard'), {'staff_month': self.last_month})
        row = self._row(prev.context, self.clerk)
        self.assertEqual((row['n_out'], row['total']), (1, 1))
        self.assertTrue(prev.context['staff_nav']['next_month'])
        self.assertFalse(res.context['staff_nav']['next_month'])  # no future months

    def test_employee_page_lists_transactions_month_wise(self):
        url = reverse('staff_activity_detail', args=[self.clerk.id])
        res = self.client.get(url)
        self.assertEqual(res.context['counts']['total'], 4)
        self.assertContains(res, 'EA-1')
        self.assertContains(res, 'Acme')
        self.assertEqual(len(res.context['months']), 12)
        self.assertEqual(res.context['months'][1]['total'], 1)
        only_out = self.client.get(url, {'type': 'OUT'})
        self.assertEqual(len(only_out.context['rows']), 1)
        prev = self.client.get(url, {'month': self.last_month})
        self.assertEqual([r['status'] for r in prev.context['rows']], ['Rent'])

    def test_only_admin_sees_it(self):
        self.client.force_login(self.clerk)
        self.assertNotContains(self.client.get(reverse('dashboard')), 'Employee Activity')
        self.assertEqual(self.client.get(reverse('staff_activity_detail', args=[self.clerk.id])).status_code, 403)
        RolePermission.objects.create(role='STOCK_IN', permissions=['stock_in', 'staff_activity'])
        self.assertContains(self.client.get(reverse('dashboard')), 'Employee Activity')


class EmployeeActivityTransferTests(TestCase):
    """Transfers count for the requester (per item requested) and the receiver
    (per item received); the receipt's stock-in is not counted twice."""

    def setUp(self):
        self.admin = User.objects.create_user(username='eat-admin', password='pass12345')
        UserProfile.objects.create(user=self.admin, role='ADMIN')
        self.requester = User.objects.create_user(username='eat-req', password='x')
        UserProfile.objects.create(user=self.requester, role='STOCK_OUT')
        self.receiver = User.objects.create_user(username='eat-rcv', password='x')
        UserProfile.objects.create(user=self.receiver, role='STOCK_IN')
        from apps.inventory.models import TransferRequestItem
        self.items = []
        for code in ('EAT-1', 'EAT-2'):
            item = _barcoded_item(code)
            self.client.force_login(self.requester)
            res = self.client.post(reverse('transfer_inventory'), {'product_id': item.id, 'destination_warehouse': 'WH2', 'remarks': 'move'}).json()
            self.assertTrue(res['success'], res)
            self.items.append((res['transfer_request_id'], TransferRequestItem.objects.get(product=item)))
        self.client.force_login(self.receiver)
        tr_id, tr_item = self.items[0]
        got = self.client.post(reverse('receive_transfer_item', args=[tr_id, tr_item.id]), {'destination_location': 'Mwh2/Rack 1'}).json()
        self.assertTrue(got['success'], got)
        self.client.force_login(self.admin)

    def _row(self, ctx, user):
        return next(r for r in ctx['staff']['rows'] if r['user'] == user)

    def test_dashboard_counts_transfers_without_double_counting(self):
        ctx = self.client.get(reverse('dashboard')).context
        req = self._row(ctx, self.requester)
        rcv = self._row(ctx, self.receiver)
        self.assertEqual((req['n_transfer'], req['total']), (2, 2))
        self.assertEqual((rcv['n_transfer'], rcv['n_in'], rcv['total']), (1, 0, 1))
        self.assertEqual(ctx['staff']['totals']['n_transfer'], 3)
        self.assertContains(self.client.get(reverse('dashboard')), 'Transfers')

    def test_detail_page_lists_transfer_rows(self):
        url = reverse('staff_activity_detail', args=[self.receiver.id])
        res = self.client.get(url)
        self.assertEqual(res.context['counts']['n_transfer'], 1)
        self.assertEqual([r['kind_label'] for r in res.context['rows']], ['Transfer Received'])
        self.assertEqual(res.context['rows'][0]['store'], 'WH1 → WH2')
        req = self.client.get(reverse('staff_activity_detail', args=[self.requester.id]), {'type': 'TRANSFER'})
        self.assertEqual([r['kind_label'] for r in req.context['rows']], ['Transfer Requested'] * 2)
        self.assertEqual(req.context['months'][0]['n_transfer'], 2)


class BulkTransferLargeFileTests(TestCase):
    """A 3,000-barcode transfer request and its receipt run in a bounded number
    of queries (no per-row lookups), so big files don't time out."""

    def setUp(self):
        from apps.categories.models import Spare
        self.user = User.objects.create_user(username='bt-admin', password='pass12345')
        UserProfile.objects.create(user=self.user, role='ADMIN')
        self.client.force_login(self.user)
        cat = SpareCategory.objects.get_or_create(name='CABLE')[0]
        Product.objects.bulk_create([Product(category=cat, serial_no=f'BT-SN-{i}', name=f'Cable {i}') for i in range(3000)])
        products = list(Product.objects.filter(serial_no__startswith='BT-SN-').order_by('id'))
        Spare.objects.bulk_create([Spare(product=p, barcode=f'BT-{i:05d}', location=f'Rack {i % 7}') for i, p in enumerate(products)])
        InventoryTransaction.objects.bulk_create([
            InventoryTransaction(product=p, transaction_type='IN', store_location='WH1', stock_status='FAULTY' if i == 0 else 'LIVE')
            for i, p in enumerate(products)])
        self.products = products

    def _xlsx(self, rows):
        book = Workbook()
        book.active.append(['Barcode No', 'Location'])
        for row in rows:
            book.active.append(list(row))
        stream = BytesIO()
        book.save(stream)
        return SimpleUploadedFile('bt.xlsx', stream.getvalue())

    def test_3000_barcodes_request_and_receive(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext
        from apps.inventory.models import InventoryTransfer, TransferRequestItem
        rows = [(f'BT-{i:05d}', '') for i in range(3000)] + [('NOPE-1', ''), ('BT-00001', '')]
        with CaptureQueriesContext(connection) as q:
            res = self.client.post(reverse('create_transfer_request'), {
                'source_warehouse': 'WH1', 'destination_warehouse': 'WH2', 'remarks': 'big move', 'file': self._xlsx(rows)}).json()
        self.assertTrue(res['success'], res.get('error'))
        self.assertEqual(res['accepted'], 3000)
        self.assertEqual(len(res['errors']), 2)
        self.assertLess(len(q), 80, 'request creation must not query per barcode')
        self.assertEqual(TransferRequestItem.objects.filter(product__serial_no__startswith='BT-SN-').count(), 3000)
        self.assertEqual(TransferRequestItem.objects.get(barcode='BT-00003').source_location, 'Rack 3')

        receipt = [(f'BT-{i:05d}', f'Mwh2/Rack {i % 5}') for i in range(3000)]
        with CaptureQueriesContext(connection) as q:
            got = self.client.post(reverse('receive_transfer_request', args=[res['request_id']]), {'file': self._xlsx(receipt)}).json()
        self.assertTrue(got['success'], got)
        self.assertEqual((got['received'], got['pending']), (3000, 0))
        self.assertLess(len(q), 120, 'receiving must not query per barcode')
        first = self.products[0]
        latest = first.transactions.order_by('-created_at', '-id').first()
        self.assertEqual((latest.transaction_type, latest.store_location, latest.stock_status), ('IN', 'WH2', 'FAULTY'))
        first.spare.refresh_from_db()
        self.assertEqual(first.spare.location, 'Mwh2/Rack 0')
        self.assertEqual(InventoryTransfer.objects.filter(product__in=self.products).count(), 3000)


class ReimportUpdatesExistingTests(TestCase):
    """Importing a barcode that already exists updates that item's details —
    everything except store, location, barcode and stock status."""

    def setUp(self):
        self.user = User.objects.create_user(username='ri-admin', password='pass12345')
        UserProfile.objects.create(user=self.user, role='ADMIN')

    def _import(self, key, rows):
        headers = list(HEADER_MAPS[key].keys())
        book = Workbook()
        book.active.append(headers)
        for row in rows:
            book.active.append([row.get(h) for h in headers])
        stream = BytesIO()
        book.save(stream)
        job = start_import_job(key, SimpleUploadedFile('ri.xlsx', stream.getvalue()), self.user, store_location='WH2')
        while job.status not in ('DONE', 'FAILED'):
            job = process_import_chunk(job, chunk_size=100, user=self.user)
        return job

    def test_spare_reimport_updates_details_not_location_or_store(self):
        from apps.categories.models import Spare
        product = _barcoded_item('RI-CBL', category='CABLE')
        spare = Spare.objects.get(product=product)
        spare.location, spare.part_no, spare.specs = 'Mwh1/Rack 1', 'OLD-PN', 'old specs'
        spare.save()
        before = InventoryTransaction.objects.filter(product=product).count()
        job = self._import('spare_cable', [{
            'Barcode No': 'RI-CBL', 'Brand': 'hp', 'Model': 'D2600', 'Part No': 'NEW-PN', 'Specs': '',
            'Serial No': 'new-serial', 'Location': 'SHOULD NOT MOVE', 'QTY': 2, 'Remark(describe exact issue)': 'refreshed',
        }])
        self.assertEqual((job.success_count, job.updated_count, job.error_count), (1, 1, 0), job.errors)
        spare.refresh_from_db()
        product.refresh_from_db()
        self.assertEqual((spare.part_no, spare.model, spare.brand.name, spare.qty, spare.remark), ('NEW-PN', 'D2600', 'HP', 2, 'refreshed'))
        self.assertEqual(spare.specs, 'old specs')             # blank cell keeps the old value
        self.assertEqual(spare.location, 'Mwh1/Rack 1')        # location never changed
        self.assertEqual(product.serial_no, 'NEW-SERIAL')
        txns = InventoryTransaction.objects.filter(product=product)
        self.assertEqual(txns.count(), before)                 # no new stock in
        self.assertEqual(txns.order_by('-id').first().store_location, 'WH1')  # store unchanged (import was WH2)

    def test_hard_disk_reimport_overwrites_details(self):
        disk = _harddisk('RI-HD', capacity='300GB', firmware='OLD1', location='Mwh1/Rack 2')
        job = self._import('harddisk_35', [{'Barcode': 'RI-HD', 'Capacity': '600GB', 'Firmware': 'NEW2', 'GPN Code': 'G-1', 'Location': 'X'}])
        self.assertEqual((job.updated_count, job.error_count), (1, 0), job.errors)
        disk.refresh_from_db()
        self.assertEqual((disk.capacity, disk.firmware, disk.gpn_code, disk.size, disk.location), ('600GB', 'NEW2', 'G-1', '3.5', 'Mwh1/Rack 2'))

    def test_memory_and_card_reimport(self):
        from apps.categories.models import Card, Memory
        cat = SpareCategory.objects.get_or_create(name='MEMORY')[0]
        p = Product.objects.create(category=cat, serial_no='RI-MEM-SN', name='Mem')
        mem = Memory.objects.create(product=p, barcode='RI-MEM', size='8GB', location='Box 1')
        InventoryTransaction.objects.create(product=p, transaction_type='IN', store_location='WH1', stock_status='LIVE')
        job = self._import('memory', [{'Barcode': 'ri-mem', 'Size': '16GB', 'Part No 1': 'M393'}])
        self.assertEqual((job.updated_count, job.error_count), (1, 0), job.errors)
        mem.refresh_from_db()
        self.assertEqual((mem.size, mem.part_no_1, mem.location), ('16GB', 'M393', 'Box 1'))

    def test_new_barcodes_still_stock_in_alongside_updates(self):
        _barcoded_item('RI-OLD', category='CABLE')
        job = self._import('spare_cable', [{'Barcode No': 'RI-OLD', 'Remark(describe exact issue)': 'x'}, {'Barcode No': 'RI-NEW', 'Serial No': 'RI-NEW-SN'}])
        self.assertEqual((job.success_count, job.updated_count, job.error_count), (2, 1, 0), job.errors)
        from apps.categories.models import Spare
        new = Spare.objects.get(barcode='RI-NEW')
        self.assertEqual(new.product.transactions.get().store_location, 'WH2')

    def test_server_component_reimport_updates_component(self):
        from apps.servers.models import ServerComponent
        cat = SpareCategory.objects.get_or_create(name='SERVER')[0]
        sp = Product.objects.create(category=cat, serial_no='RI-SRV', name='Server')
        server = Server.objects.create(product=sp, service_tag='RI-SRV', machine_no='M1', machine_type='RACK SERVER', group='rack_server')
        part = _barcoded_item('RI-SRV-MB', category='MOTHER BOARD')
        comp = ServerComponent.objects.create(server=server, product=part, spare_type='MOTHER BOARD', barcode='RI-SRV-MB', location='Rack 5')
        job = self._import('server_rack_server', [{
            'System Service Tag No': 'RI-SRV', 'Machine no': 'M1-NEW', 'Spares Type': 'MOTHER BOARD',
            'Part No': 'MB-PN-2', 'Barcode No': 'RI-SRV-MB', 'Location': 'elsewhere'}])
        self.assertEqual((job.updated_count, job.error_count), (1, 0), job.errors)
        comp.refresh_from_db()
        server.refresh_from_db()
        self.assertEqual((comp.part_no, comp.location, server.machine_no), ('MB-PN-2', 'Rack 5', 'M1-NEW'))


class ReimportEveryImportTypeTests(TestCase):
    """Every stock-in import option (all spare categories, LTO, hard disks,
    memory, cards, CPU, SFP, rail kits, networking, controller, servers)
    updates an existing barcode instead of failing — and never changes its
    store, location or reference location."""

    def setUp(self):
        self.user = User.objects.create_user(username='rie-admin', password='pass12345')
        UserProfile.objects.create(user=self.user, role='ADMIN')

    def _run(self, key, rows):
        headers = list(HEADER_MAPS[key].keys())
        book = Workbook()
        book.active.append(headers)
        for row in rows:
            book.active.append([row.get(h) for h in headers])
        stream = BytesIO()
        book.save(stream)
        job = start_import_job(key, SimpleUploadedFile('rie.xlsx', stream.getvalue()), self.user, store_location='WH1')
        while job.status not in ('DONE', 'FAILED'):
            job = process_import_chunk(job, chunk_size=100, user=self.user)
        return job

    def _records(self, barcode):
        from apps.core.importers import _inventory_records, existing_product_by_barcode
        product = existing_product_by_barcode(barcode)
        self.assertIsNotNone(product, barcode)
        return product, _inventory_records(product)

    def test_every_import_option(self):
        from apps.core.importers import SERVER_GROUP_IMPORTS
        keys = [k for k in HEADER_MAPS if k != 'stock_out' and not k.endswith('_stock_out') and k != 'controller'
                and k not in SERVER_GROUP_IMPORTS]
        checked = []
        for n, key in enumerate(keys):
            headers = HEADER_MAPS[key]
            col = {v: k for k, v in headers.items()}
            barcode = f'RIE-{n:03d}'
            first = {col['barcode']: barcode, col.get('serial_no', 'x'): f'SN-RIE-{n}',
                     col.get('location', 'x'): 'Rack 1', col.get('reference_location', 'x'): 'REF A'}
            if 'service_tag' in col:
                first.update({col['service_tag']: f'TAG-RIE-{n}', col['spare_type']: 'MOTHER BOARD', col['machine_no']: f'M-{n}'})
            if 'category' in col:
                first[col['category']] = 'FRONT BEZEL' if key != 'networking_spare' else 'ROUTER MODULE'
            job = self._run(key, [first])
            self.assertEqual((job.error_count, job.updated_count), (0, 0), (key, job.errors))

            # Re-import the same barcode with a new remark, location and reference location.
            remark_col = col.get('remark')
            second = dict(first)
            second[col.get('location', 'x')] = 'SHOULD NOT MOVE'
            second[col.get('reference_location', 'x')] = 'SHOULD NOT CHANGE'
            if remark_col:
                second[remark_col] = f'updated {key}'
            job = self._run(key, [second])
            self.assertEqual((job.error_count, job.updated_count), (0, 1), (key, job.errors))
            product, records = self._records(barcode)
            for obj in records:
                if hasattr(obj, 'location'):
                    self.assertNotEqual(obj.location, 'SHOULD NOT MOVE', (key, type(obj).__name__))
                if hasattr(obj, 'reference_location'):
                    self.assertNotEqual(obj.reference_location, 'SHOULD NOT CHANGE', (key, type(obj).__name__))
            if remark_col:
                self.assertTrue(any(getattr(o, 'remark', None) == f'updated {key}' for o in records), key)
            self.assertEqual(InventoryTransaction.objects.filter(product=product, transaction_type='IN').count(), 1, key)
            checked.append(key)
        self.assertGreaterEqual(len(checked), 25)

    def test_controller_rows(self):
        col = {v: k for k, v in HEADER_MAPS['controller'].items()}
        parent = {col['spare_type']: 'CONTROLLER', col['serial_no']: 'RIE-CTRL-SN', col['barcode']: 'RIE-CTRL',
                  col['location']: 'Rack 3', col.get('remark', 'x'): 'first'}
        child = {col['spare_type']: 'CACHE MEMORY', col['serial_no']: 'RIE-CHILD-SN', col['barcode']: 'RIE-CHILD',
                 col['parent_child_location']: 'RIE-CTRL-SN', col['location']: 'Rack 3', col.get('remark', 'x'): 'first'}
        self.assertEqual(self._run('controller', [parent, child]).error_count, 0)
        parent2 = {**parent, col['location']: 'MOVED', col.get('remark', 'x'): 'second'}
        child2 = {**child, col['location']: 'MOVED', col.get('remark', 'x'): 'second'}
        job = self._run('controller', [parent2, child2])
        self.assertEqual((job.error_count, job.updated_count), (0, 2), job.errors)
        _, records = self._records('RIE-CHILD')
        spare = next(o for o in records if type(o).__name__ == 'Spare')
        self.assertEqual((spare.remark, spare.location, spare.controller.barcode), ('second', 'Rack 3', 'RIE-CTRL'))


class ChunkedTransferUploadTests(TestCase):
    """The transfer page reads the file once, then sends rows in chunks."""

    def setUp(self):
        self.user = User.objects.create_user(username='ct-admin', password='pass12345')
        UserProfile.objects.create(user=self.user, role='ADMIN')
        self.client.force_login(self.user)
        for i in range(6):
            _barcoded_item(f'CT-{i}')

    def _xlsx(self, rows):
        book = Workbook()
        book.active.append(['Barcode No', 'Location'])
        for row in rows:
            book.active.append(list(row))
        stream = BytesIO()
        book.save(stream)
        return SimpleUploadedFile('ct.xlsx', stream.getvalue())

    def _json(self, url, rows):
        import json
        return self.client.post(url, json.dumps({'rows': rows}), content_type='application/json').json()

    def test_request_and_receive_in_chunks(self):
        read = self.client.post(reverse('transfer_read_file'), {'file': self._xlsx(
            [(f'CT-{i}', '') for i in range(6)] + [('CT-0', ''), ('NOPE', '')])}).json()
        self.assertTrue(read['success'])
        self.assertEqual(len(read['rows']), 7)
        self.assertIn('duplicate', read['errors'][0])
        started = self.client.post(reverse('transfer_start'), {'source_warehouse': 'WH1', 'destination_warehouse': 'WH1', 'remarks': 'shuffle'}).json()
        tr = started['request_id']
        a = self._json(reverse('transfer_add_rows', args=[tr]), read['rows'][:4])
        b = self._json(reverse('transfer_add_rows', args=[tr]), read['rows'][4:])
        self.assertEqual(a['accepted'] + b['accepted'], 6)
        self.assertEqual(len(b['errors']), 1)  # NOPE
        done = self.client.post(reverse('transfer_finish', args=[tr])).json()
        self.assertEqual((done['success'], done['accepted']), (True, 6))

        rows = [{'row': i + 2, 'barcode': f'CT-{i}', 'location': f'Rack {i}'} for i in range(6)]
        r1 = self._json(reverse('transfer_receive_rows', args=[tr]), rows[:3])
        self.assertEqual((r1['received'], r1['pending']), (3, 3))
        from apps.inventory.models import TransferRequest
        self.assertEqual(TransferRequest.objects.get(id=tr).status, 'PARTIAL')
        r2 = self._json(reverse('transfer_receive_rows', args=[tr]), rows[3:] + [{'row': 99, 'barcode': 'CT-0', 'location': 'x'}])
        self.assertEqual((r2['received'], r2['pending'], len(r2['errors'])), (3, 0, 1))
        self.assertEqual(TransferRequest.objects.get(id=tr).status, 'COMPLETED')

    def test_empty_request_is_removed(self):
        from apps.inventory.models import TransferRequest
        tr = self.client.post(reverse('transfer_start'), {'source_warehouse': 'WH2', 'destination_warehouse': 'WH1'}).json()['request_id']
        res = self._json(reverse('transfer_add_rows', args=[tr]), [{'row': 2, 'barcode': 'CT-1'}])
        self.assertEqual(res['accepted'], 0)   # CT-1 is in WH1, not WH2
        self.assertFalse(self.client.post(reverse('transfer_finish', args=[tr])).json()['success'])
        self.assertFalse(TransferRequest.objects.filter(id=tr).exists())

    def test_page_uses_chunked_upload(self):
        html = self.client.get(reverse('transfer_request_page')).content.decode()
        self.assertIn(reverse('transfer_read_file'), html)
        self.assertIn('transfer-progress', html)


class TransferCancelTests(TestCase):
    """Cancel a whole transfer request or one item; it is recorded on the
    request / item, in each item's history and in the Activity Trail."""

    def setUp(self):
        from apps.core.models import ActivityLog
        from apps.inventory.models import TransferRequest, TransferRequestItem
        self.ActivityLog, self.TR, self.TRI = ActivityLog, TransferRequest, TransferRequestItem
        self.user = User.objects.create_user(username='tc-admin', password='pass12345')
        UserProfile.objects.create(user=self.user, role='ADMIN')
        self.client.force_login(self.user)
        self.items = [_barcoded_item(f'TC-{i}') for i in range(3)]
        tr = self.TR.objects.create(source_warehouse='WH1', destination_warehouse='WH2', requested_by=self.user)
        for p in self.items:
            self.TRI.objects.create(request=tr, product=p, barcode=p.spare.barcode, source_location='Rack 1')
        self.tr = tr

    def _cancel(self, reason='Wrong store chosen', item=None):
        url = (reverse('cancel_transfer_item', args=[self.tr.id, item.id]) if item
               else reverse('cancel_transfer_request', args=[self.tr.id]))
        return self.client.post(url, {'reason': reason}).json()

    def test_cancel_whole_request(self):
        res = self._cancel()
        self.assertEqual((res['success'], res['cancelled'], res['status']), (True, 3, 'CANCELLED'))
        self.tr.refresh_from_db()
        self.assertEqual((self.tr.status, self.tr.cancel_reason, self.tr.cancelled_by), ('CANCELLED', 'Wrong store chosen', self.user))
        self.assertEqual(self.TRI.objects.filter(request=self.tr, cancelled_at__isnull=False).count(), 3)
        log = self.ActivityLog.objects.get(action='TRANSFER_CANCELLED')
        self.assertIn('Wrong store chosen', log.remarks)
        self.assertEqual(log.new_values['items_cancelled'], 3)
        from apps.core.models import AssetTimelineEvent
        self.assertEqual(AssetTimelineEvent.objects.filter(product__in=self.items, remarks__contains='cancelled').count(), 3)
        # The items are free again: a new transfer of the same item works.
        again = self.client.post(reverse('transfer_inventory'), {'product_id': self.items[0].id, 'destination_warehouse': 'WH2', 'remarks': 'retry'}).json()
        self.assertTrue(again['success'], again)
        # Nothing left to cancel / receive.
        self.assertFalse(self._cancel()['success'])
        tri = self.TRI.objects.filter(request=self.tr).first()
        got = self.client.post(reverse('receive_transfer_item', args=[self.tr.id, tri.id]), {'destination_location': 'x'}).json()
        self.assertFalse(got['success'])

    def test_cancel_one_item_keeps_the_rest(self):
        first = self.TRI.objects.filter(request=self.tr).order_by('id').first()
        res = self._cancel('Item damaged', item=first)
        self.assertEqual((res['success'], res['status']), (True, 'PENDING'))
        first.refresh_from_db()
        self.assertEqual((first.cancel_reason, first.cancelled_by), ('Item damaged', self.user))
        log = self.ActivityLog.objects.get(action='TRANSFER_CANCELLED')
        self.assertEqual((log.barcode, log.entity_id), (first.barcode, str(first.product_id)))
        # Receive the other two -> request completes (with one cancelled).
        rows = [{'row': 2, 'barcode': 'TC-1', 'location': 'R1'}, {'row': 3, 'barcode': 'TC-2', 'location': 'R2'},
                {'row': 4, 'barcode': 'TC-0', 'location': 'R0'}]
        import json
        got = self.client.post(reverse('transfer_receive_rows', args=[self.tr.id]), json.dumps({'rows': rows}),
                               content_type='application/json').json()
        self.assertEqual((got['received'], got['pending'], len(got['errors'])), (2, 0, 1))
        self.tr.refresh_from_db()
        self.assertEqual(self.tr.status, 'COMPLETED')
        detail = self.client.get(reverse('transfer_request_detail', args=[self.tr.id]), {'state': 'cancelled'})
        self.assertContains(detail, 'Item damaged')
        self.assertEqual(detail.context['counts']['cancelled'], 1)

    def test_reason_required_and_pages_show_cancel(self):
        self.assertFalse(self._cancel(reason='  ')['success'])
        self.assertContains(self.client.get(reverse('transfer_request_page')), 'cancel-transfer-btn')
        self.assertContains(self.client.get(reverse('transfer_request_detail', args=[self.tr.id])), 'Cancel request')
        self._cancel()
        page = self.client.get(reverse('transfer_request_page'))
        self.assertEqual([r.id for r in page.context['cancelled_requests']], [self.tr.id])
        self.assertNotContains(self.client.get(reverse('transfer_request_detail', args=[self.tr.id])), 'Cancel request')

    def test_permission(self):
        viewer = User.objects.create_user(username='tc-viewer', password='x')
        UserProfile.objects.create(user=viewer, role='READONLY_LIVE')
        self.client.force_login(viewer)
        self.assertEqual(self.client.post(reverse('cancel_transfer_request', args=[self.tr.id]), {'reason': 'x'}).status_code, 403)


class ExportPermissionTests(TestCase):
    """Each kind of export has its own permission in Role Settings."""

    def setUp(self):
        self.item = _barcoded_item('EXP-LIVE', category='CABLE')
        sold = _barcoded_item('EXP-SOLD', category='CABLE')
        InventoryTransaction.objects.create(product=sold, transaction_type='OUT', store_location='WH1', stock_status='RENT', client_name='Acme')
        _barcoded_item('EXP-FLT', category='CABLE', status='FAULTY')

    def _login(self, perms):
        user = User.objects.create_user(username=f'exp-{len(perms)}-{"-".join(perms)[:20]}', password='x')
        UserProfile.objects.create(user=user, role='STOCK_IN')
        RolePermission.objects.update_or_create(role='STOCK_IN', defaults={'permissions': perms})
        self.client.force_login(user)

    def _codes(self):
        urls = {
            'live': reverse('inventory_export', args=['spare_cable', 'live']),
            'sold': reverse('inventory_export', args=['spare_cable', 'sold']) + '?status=RENT',
            'faulty': reverse('inventory_export', args=['spare_cable', 'faulty']),
            'server_live': reverse('server_export', args=['live']),
            'server_faulty': reverse('server_export', args=['faulty']),
            'controller_sold': reverse('controller_export', args=['sold']),
            'status_list': reverse('stock_out_status_export', args=['RENT']),
            'register': reverse('stock_out_register_export'),
            'audit': reverse('audit_report_export'),
        }
        return {k: self.client.get(u).status_code for k, u in urls.items()}

    def test_each_export_needs_its_own_permission(self):
        self._login(['view_live', 'export_live'])
        codes = self._codes()
        self.assertEqual((codes['live'], codes['server_live']), (200, 200))
        for k in ('sold', 'faulty', 'server_faulty', 'controller_sold', 'status_list', 'register', 'audit'):
            self.assertEqual(codes[k], 403, k)

        self._login(['sold_view', 'export_sold'])
        codes = self._codes()
        self.assertEqual((codes['sold'], codes['controller_sold'], codes['status_list']), (200, 200, 200))
        self.assertEqual((codes['live'], codes['faulty']), (403, 403))

        self._login(['export_faulty'])
        codes = self._codes()
        self.assertEqual((codes['faulty'], codes['server_faulty']), (200, 200))

        self._login(['stock_out_register', 'export_stock_out_register', 'audit_view', 'export_audit'])
        codes = self._codes()
        self.assertEqual((codes['register'], codes['audit'], codes['live']), (200, 200, 403))

    def test_faulty_and_stock_status_exports_have_the_right_rows(self):
        self._login(['export_faulty', 'export_sold'])
        faulty = xlsx_text(self.client.get(reverse('inventory_export', args=['spare_cable', 'faulty'])))
        self.assertIn('SN-EXP-FLT', faulty)
        self.assertNotIn('SN-EXP-LIVE', faulty)
        rent = self.client.get(reverse('stock_out_status_export', args=['RENT'])).content.decode()
        self.assertIn('SN-EXP-SOLD', rent)
        self.assertIn('Acme', rent)

    def test_buttons_follow_permissions_and_options_in_role_settings(self):
        self._login(['view_live', 'sold_view'])
        self.assertNotContains(self.client.get(reverse('stock_out_status_list', args=['RENT'])), reverse('stock_out_status_export', args=['RENT']))
        self._login(['view_live', 'sold_view', 'export_sold', 'export_faulty'])
        self.assertContains(self.client.get(reverse('stock_out_status_list', args=['RENT'])), reverse('stock_out_status_export', args=['RENT']))
        self.assertContains(self.client.get(reverse('inventory_faulty', args=['spare_cable'])), reverse('inventory_export', args=['spare_cable', 'faulty']))
        admin = User.objects.create_user(username='exp-admin', password='x')
        UserProfile.objects.create(user=admin, role='ADMIN')
        self.client.force_login(admin)
        html = self.client.get(reverse('role_permission_settings')).content.decode()
        for perm in ('export_live', 'export_sold', 'export_faulty', 'export_stock_out_register', 'export_audit'):
            self.assertIn(f'name="{perm}"', html)
            self.assertTrue(has_permission(admin, perm))


class ProductNameFollowsUpdatesTests(TestCase):
    """Re-importing changed details renames the product when they are part of its name."""

    def setUp(self):
        self.user = User.objects.create_user(username='pn-admin', password='pass12345')
        UserProfile.objects.create(user=self.user, role='ADMIN')

    def _import(self, key, rows):
        headers = list(HEADER_MAPS[key].keys())
        book = Workbook()
        book.active.append(headers)
        for row in rows:
            book.active.append([row.get(h) for h in headers])
        stream = BytesIO()
        book.save(stream)
        job = start_import_job(key, SimpleUploadedFile('pn.xlsx', stream.getvalue()), self.user)
        while job.status not in ('DONE', 'FAILED'):
            job = process_import_chunk(job, chunk_size=100, user=self.user)
        self.assertEqual(job.error_count, 0, job.errors)
        return job

    def test_hard_disk_name_follows_capacity(self):
        from apps.categories.models import HardDisk
        self._import('harddisk_25', [{'Barcode': 'PN-HD', 'Brand': 'IBM', 'OEM': 'SEAGATE', 'Capacity': '300GB', 'Interface(Sas/Sata/Fc)': 'SAS'}])
        disk = HardDisk.objects.get(barcode='PN-HD')
        self.assertEqual(disk.product.name, 'HDD - 300GB SAS 2.5 - IBM (SEAGATE')
        self._import('harddisk_25', [{'Barcode': 'PN-HD', 'Capacity': '600GB', 'Remark': 'x'}])
        disk.product.refresh_from_db()
        self.assertEqual(disk.product.name, 'HDD - 600GB SAS 2.5 - IBM (SEAGATE')

    def test_spare_name_follows_model_and_brand_but_not_remark(self):
        from apps.categories.models import Spare
        self._import('spare_cable', [{'Barcode No': 'PN-CBL', 'Brand': 'HP', 'Model': 'D2600'}])
        spare = Spare.objects.get(barcode='PN-CBL')
        self.assertEqual(spare.product.name, 'CABLE - D2600 - HP')
        self._import('spare_cable', [{'Barcode No': 'PN-CBL', 'Remark(describe exact issue)': 'only a remark'}])
        spare.product.refresh_from_db()
        self.assertEqual(spare.product.name, 'CABLE - D2600 - HP')
        self._import('spare_cable', [{'Barcode No': 'PN-CBL', 'Brand': 'dell', 'Model': 'MD1200'}])
        spare.product.refresh_from_db()
        self.assertEqual(spare.product.name, 'CABLE - MD1200 - DELL')

    def test_custom_name_keeps_wording_and_swaps_changed_value(self):
        from apps.categories.models import Spare
        self._import('spare_cable', [{'Barcode No': 'PN-CUS', 'Brand': 'HP', 'Model': 'D2600'}])
        product = Spare.objects.get(barcode='PN-CUS').product
        Product.objects.filter(pk=product.pk).update(name='Shelf cable for D2600 enclosure')
        self._import('spare_cable', [{'Barcode No': 'PN-CUS', 'Model': 'D3700'}])
        product.refresh_from_db()
        self.assertEqual(product.name, 'Shelf cable for D3700 enclosure')

    def test_memory_and_card_names(self):
        from apps.categories.models import Card, Memory
        self._import('memory', [{'Barcode': 'PN-MEM', 'Brand': 'SAMSUNG', 'Size': '8GB', 'OEM': 'HP'}])
        mem = Memory.objects.get(barcode='PN-MEM')
        before = mem.product.name
        self._import('memory', [{'Barcode': 'PN-MEM', 'Size': '16GB'}])
        mem.product.refresh_from_db()
        self.assertEqual(mem.product.name, before.replace('8GB', '16GB'))
        col = {v: k for k, v in HEADER_MAPS['card'].items()}
        self._import('card', [{col['barcode']: 'PN-CARD', col['brand']: 'HP', col['brand_model_no']: 'P440AR'}])
        card = Card.objects.get(barcode='PN-CARD')
        self.assertEqual(card.product.name, 'CARD - P440AR - HP')
        self._import('card', [{col['barcode']: 'PN-CARD', col['brand_model_no']: 'P840AR'}])
        card.product.refresh_from_db()
        self.assertEqual(card.product.name, 'CARD - P840AR - HP')


class SheetLayoutExportTests(TestCase):
    """Exports use the master sheets' columns, for live and stocked-out stock."""

    def setUp(self):
        self.user = User.objects.create_user(username='sl-admin', password='pass12345')
        UserProfile.objects.create(user=self.user, role='ADMIN')
        self.client.force_login(self.user)

    def _sheet(self, url):
        res = self.client.get(url)
        self.assertEqual(res.status_code, 200, url)
        self.assertIn('spreadsheetml', res['Content-Type'])
        rows = list(load_workbook(BytesIO(res.content), read_only=True).worksheets[0].iter_rows(values_only=True))
        return list(rows[0]), [dict(zip(rows[0], r)) for r in rows[1:]]

    def test_every_family_has_its_sheet_columns(self):
        from apps.categories.exports import (CARD_COLUMNS, CPU_COLUMNS, HARDDISK_COLUMNS, LIVE_TAIL, MEMORY_COLUMNS,
                                             NETWORKING_COLUMNS, OUT_TAIL, RAILKIT_COLUMNS, SFP_COLUMNS, SPARE_COLUMNS)
        cases = {'spare_cable': SPARE_COLUMNS, 'card': CARD_COLUMNS, 'cpu': CPU_COLUMNS, 'memory': MEMORY_COLUMNS,
                 'harddisk_25': HARDDISK_COLUMNS, 'sfp': SFP_COLUMNS, 'railkit': RAILKIT_COLUMNS,
                 'networking_spare': NETWORKING_COLUMNS}
        for kind, columns in cases.items():
            head, _ = self._sheet(reverse('inventory_export', args=[kind, 'live']))
            self.assertEqual(head, columns + LIVE_TAIL, kind)
            head, _ = self._sheet(reverse('inventory_export', args=[kind, 'sold']))
            self.assertEqual(head, columns + OUT_TAIL, kind)

    def test_values_fill_every_column(self):
        from apps.categories.models import CPU, Spare
        cat = SpareCategory.objects.get_or_create(name='PROCESSOR')[0]
        p = Product.objects.create(category=cat, serial_no='SL-CPU-SN', name='cpu')
        CPU.objects.create(product=p, barcode='SL-CPU', model='E5-2680', part_no='SR1A6', no_of_cores='10',
                           no_of_threads='20', ghz='2.8', frequency='2800', cache='25MB', gen='V2', location='Box 1',
                           reference_location='REF', remark='ok')
        InventoryTransaction.objects.create(product=p, transaction_type='IN', store_location='WH2', stock_status='LIVE')
        _, rows = self._sheet(reverse('inventory_export', args=['cpu', 'live']))
        row = rows[0]
        self.assertEqual((row['Sr.No'], row['Product'], row['Model'], row['No of Cores'], row['GHZ'], row['GEN'], row['Barcode'],
                          row['Location'], row['Store'], row['Stock In Status']),
                         (1, 'PROCESSOR', 'E5-2680', '10', '2.8', 'V2', 'SL-CPU', 'Box 1', 'WH2', 'LIVE'))

        sold = _barcoded_item('SL-SOLD', category='CABLE')
        Spare.objects.filter(product=sold).update(model='D2600', specs='2M', alt_serial_no='ALT-1', qty=3)
        InventoryTransaction.objects.create(product=sold, transaction_type='OUT', store_location='WH1', stock_status='SALE',
                                            client_name='Acme', invoice_no='INV-1', olf_dc_number='DC-1')
        _, rows = self._sheet(reverse('inventory_export', args=['spare_cable', 'sold']) + '?status=SALE')
        row = rows[0]
        self.assertEqual((row['Barcode No'], row['Model'], row['Specs'], row['Alt Serial. no'], row['QTY'],
                          row['Client Name'], row['Invoice No'], row['OLF / DC No'], row['Stock Status']),
                         ('SL-SOLD', 'D2600', '2M', 'ALT-1', 3, 'Acme', 'INV-1', 'DC-1', 'SALE'))

    def test_live_export_imports_straight_back(self):
        from apps.core.importers import REQUIRED_HEADERS, _normalize_header, _sheet_header
        for kind in ('spare_cable', 'card', 'cpu', 'memory', 'harddisk_25', 'sfp', 'railkit', 'networking_spare'):
            head, _ = self._sheet(reverse('inventory_export', args=[kind, 'live']))
            present = {_sheet_header(h, kind) for h in head}
            missing = [h for h in REQUIRED_HEADERS[kind] if _normalize_header(h) not in present]
            self.assertEqual(missing, [], kind)

    def test_sold_server_export_includes_its_parts(self):
        from apps.servers.models import ServerComponent
        cat = SpareCategory.objects.get_or_create(name='SERVER')[0]
        sp = Product.objects.create(category=cat, serial_no='SL-SRV', name='Server')
        server = Server.objects.create(product=sp, service_tag='SL-SRV', machine_no='M1', group='rack_server', model='R630')
        InventoryTransaction.objects.create(product=sp, transaction_type='IN', store_location='WH1', stock_status='LIVE')
        part = _barcoded_item('SL-SRV-MB', category='MOTHER BOARD')
        ServerComponent.objects.create(server=server, product=part, spare_type='MOTHER BOARD', barcode='SL-SRV-MB')
        self.client.post(reverse('stock_out'), {'product_id': sp.id, 'stock_status': 'SALE', 'client_name': 'Acme', 'invoice_no': 'INV-9'})
        head, rows = self._sheet(reverse('server_export', args=['sold']) + '?group=rack_server')
        self.assertEqual(head[-6:], ['Store', 'Client Name', 'Invoice No', 'OLF / DC No', 'Stock Status', 'Stock Out Date'])
        self.assertEqual([r['Spares Type'] for r in rows], ['CABINET', 'MOTHER BOARD'])
        self.assertEqual({r['Client Name'] for r in rows}, {'Acme'})

    def test_extra_sheet_columns_import(self):
        from apps.categories.models import HardDisk, Memory
        headers = list(HEADER_MAPS['memory'].keys())
        self.assertIn('New Location', headers)
        self.assertIn('Status', HEADER_MAPS['harddisk_25'])
        self.assertIn('GEN', HEADER_MAPS['cpu'])
        from apps.core.importers import REQUIRED_HEADERS
        for key, col in (('memory', 'New Location'), ('harddisk_25', 'Status'), ('cpu', 'GEN')):
            self.assertNotIn(col, REQUIRED_HEADERS[key])  # optional: old sheets without it still import


class TransferReferenceLocationTests(TestCase):
    """Reference Location is optional per transferred item: only items given a
    value change, and a product type without that field is skipped, not an error."""

    def setUp(self):
        from apps.categories.models import Spare
        self.user = User.objects.create_user(username='rl-admin', password='pass12345')
        UserProfile.objects.create(user=self.user, role='ADMIN')
        self.client.force_login(self.user)
        self.items = [_barcoded_item(f'RL-{i}') for i in range(5)]
        Spare.objects.filter(product__in=self.items).update(location='Old', reference_location='OLD REF')

    def _xlsx(self, header, rows):
        book = Workbook()
        book.active.append(header)
        for row in rows:
            book.active.append(list(row))
        stream = BytesIO()
        book.save(stream)
        return SimpleUploadedFile('rl.xlsx', stream.getvalue())

    def _json(self, name, tr, rows):
        import json
        res = self.client.post(reverse(name, args=[tr]), json.dumps({'rows': rows}), content_type='application/json')
        self.assertEqual(res.status_code, 200)
        return res.json()

    def _read(self, header, rows):
        return self.client.post(reverse('transfer_read_file'), {'file': self._xlsx(header, rows)}).json()['rows']

    def _refs(self):
        from apps.categories.models import Spare
        return list(Spare.objects.filter(product__in=self.items).order_by('barcode').values_list('reference_location', flat=True))

    def _bulk_request(self, header=('Barcode No',), rows=None):
        rows = rows or [(f'RL-{i}',) for i in range(5)]
        tr = self.client.post(reverse('transfer_start'), {'source_warehouse': 'WH1', 'destination_warehouse': 'WH2'}).json()['request_id']
        self.assertEqual(self._json('transfer_add_rows', tr, self._read(header, rows))['accepted'], 5)
        self.assertTrue(self.client.post(reverse('transfer_finish', args=[tr])).json()['success'])
        return tr

    def test_bulk_receipt_updates_only_the_two_with_a_value(self):
        tr = self._bulk_request()
        rows = self._read(['Barcode No', 'Updated Location', 'Reference Location'],
                          [(f'RL-{i}', f'New {i}', 'NEW REF' if i in (1, 3) else None) for i in range(5)])
        self.assertEqual(self._json('transfer_receive_rows', tr, rows)['received'], 5)
        self.assertEqual(self._refs(), ['OLD REF', 'NEW REF', 'OLD REF', 'NEW REF', 'OLD REF'])

    def test_value_in_request_file_is_applied_only_on_receipt(self):
        tr = self._bulk_request(['Barcode No', 'Reference Location'], [(f'RL-{i}', 'FROM REQUEST' if i == 0 else '') for i in range(5)])
        self.assertEqual(set(self._refs()), {'OLD REF'})
        rows = self._read(['Barcode No', 'Location'], [(f'RL-{i}', 'New') for i in range(5)])
        self._json('transfer_receive_rows', tr, rows)
        self.assertEqual(self._refs(), ['FROM REQUEST'] + ['OLD REF'] * 4)

    def test_product_without_the_field_does_not_crash(self):
        from apps.inventory import views
        tr = self._bulk_request()
        real, odd = views._related_inventory_objects, self.items[0].id
        # Stand-in for a product type whose record has no Reference Location field.
        fake = lambda product: [product.category] if product.id == odd else real(product)
        rows = self._read(['Barcode No', 'Location', 'Reference Location'], [(f'RL-{i}', 'New', 'X') for i in range(5)])
        with mock.patch.object(views, '_related_inventory_objects', side_effect=fake):
            got = self._json('transfer_receive_rows', tr, rows)
        self.assertEqual((got['received'], got['errors']), (5, []))
        self.assertEqual(self._refs(), ['OLD REF', 'X', 'X', 'X', 'X'])

    def test_single_transfer(self):
        from apps.inventory.models import TransferRequestItem

        def transfer(product, requested, received):
            res = self.client.post(reverse('transfer_inventory'), {
                'product_id': product.id, 'destination_warehouse': 'WH2', 'remarks': 'x', 'reference_location': requested}).json()
            item = TransferRequestItem.objects.get(product=product)
            data = {'destination_location': 'Rack 9'}
            if received is not None:
                data['reference_location'] = received
            self.assertTrue(self.client.post(reverse('receive_transfer_item', args=[res['transfer_request_id'], item.id]), data).json()['success'])
        transfer(self.items[0], '', '')                   # nothing given -> kept
        transfer(self.items[1], 'REQ', 'REQ')             # given when requesting
        transfer(self.items[2], '', 'AT RECEIPT')         # given when approving
        transfer(self.items[3], 'REQ', '')                # cleared when approving -> kept
        transfer(self.items[4], '', 'L' * 400)            # too long -> cut, not an error
        self.assertEqual(self._refs(), ['OLD REF', 'REQ', 'AT RECEIPT', 'OLD REF', 'L' * 255])

    def test_old_one_shot_excel_endpoints(self):
        tr = self.client.post(reverse('create_transfer_request'), {
            'source_warehouse': 'WH1', 'destination_warehouse': 'WH2',
            'file': self._xlsx(['Barcode'], [(f'RL-{i}',) for i in range(5)])}).json()['request_id']
        got = self.client.post(reverse('receive_transfer_request', args=[tr]), {
            'file': self._xlsx(['Barcode', 'Location', 'Ref. Location'], [('RL-0', 'N', 'R0'), ('RL-1', 'N', None)])}).json()
        self.assertEqual(got['received'], 2)
        self.assertEqual(self._refs()[:2], ['R0', 'OLD REF'])
