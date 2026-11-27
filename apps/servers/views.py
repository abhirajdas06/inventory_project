import json
import traceback
from datetime import date
 
from django.utils import timezone
from apps.core.search import apply_search, item_lookups
from django.contrib import messages
from django.http import JsonResponse
from django.http import HttpResponse
from django.shortcuts import render, redirect
from django.db.models import Exists, OuterRef, Q, Subquery, Value, CharField
from django.db.models.functions import Coalesce, Concat
from django.contrib.postgres.aggregates import StringAgg
 
from apps.core.models import Product, SpareCategory, Brand
from apps.core.services import create_server_with_components, add_server_component
from apps.core.permissions import can_export, has_permission
from apps.core.pagination import paginated_list_context
from apps.inventory.models import InventoryFreezeRecord, InventoryTransaction
from apps.servers.models import Server, ServerComponent
 
 
# ── Create ────────────────────────────────────────────────
def _mark_latest_stock_in_user(product, user):
    if not product or not getattr(user, 'is_authenticated', False):
        return
    txn = InventoryTransaction.objects.filter(
        product=product,
        transaction_type='IN',
    ).order_by('-created_at').first()
    if txn:
        txn.performed_by = user
        txn.save(update_fields=['performed_by'])


def _exclude_out_or_frozen(qs):
    latest_freeze = InventoryFreezeRecord.objects.filter(
        product=OuterRef('product')
    ).order_by('-frozen_at', '-id')
    return qs.annotate(
        latest_freeze_status=Subquery(latest_freeze.values('status')[:1])
    ).exclude(latest_type='OUT').filter(
        Q(latest_freeze_status__isnull=True) | ~Q(latest_freeze_status='FROZEN')
    )


def add_server(request):
    if request.method == 'POST':
        try:
            server_data = {
                # server identity
                'machine_type':           request.POST.get('machine_type', ''),
                'group':                  request.POST.get('group', ''),
                'machine_no':             request.POST.get('machine_no', ''),
                'service_tag':            request.POST.get('service_tag', ''),
                'model':                  request.POST.get('model', ''),
                'brand':                  request.POST.get('brand', ''),
                # cabinet fields  ← NEW
                'part_no':                request.POST.get('part_no', ''),
                'alt_part_no':            request.POST.get('alt_part_no', ''),
                'alt_serial_no':          request.POST.get('alt_serial_no', ''),
                'specs':                  request.POST.get('specs', ''),
                'qty':                    request.POST.get('qty', 1),
                'barcode':                request.POST.get('barcode', ''),
                # testing
                'testing_date':           timezone.localdate().isoformat(),  # always today
                'tested_by':              request.POST.get('tested_by', ''),
                # status / location
                'status':                 request.POST.get('status', 'WORKING'),
                'location':               request.POST.get('location', ''),
                'reference_location':     request.POST.get('reference_location', ''),
                'parent_child_location':  request.POST.get('parent_child_location', ''),
                'remark':                 request.POST.get('remark', ''),
                'store_location':         request.POST.get('store_location', 'WH1'),
                'stock_status':           request.POST.get('stock_status', 'LIVE'),
            }
 
            comp_fields = [
                'spare_type', 'brand', 'model',
                'part_no', 'alt_part_no',
                'serial_no', 'alt_serial_no',
                'specs', 'barcode', 'qty',
                'working_status', 'location',
                'reference_location', 'parent_child_location', 'remark',
            ]
 
            lists      = {f: request.POST.getlist(f'comp_{f}[]') for f in comp_fields}
            total      = len(lists['serial_no'])
            components = []
 
            for i in range(total):
                row = {}
                for f in comp_fields:
                    try:
                        row[f] = lists[f][i]
                    except IndexError:
                        row[f] = ''
                components.append(row)
 
            server = create_server_with_components(server_data, components)
            _mark_latest_stock_in_user(server.product, request.user)
            for component in server.components.select_related('product'):
                _mark_latest_stock_in_user(component.product, request.user)
            messages.success(request, 'Server created successfully.')
            return redirect('server_group_list', server.group) if server.group else redirect('server_list')

        except Exception as e:
            import traceback
            traceback.print_exc()
            messages.error(request, str(e))

    return render(request, 'servers/add_server.html', {
        'brands':           Brand.objects.all(),
        'spare_categories': SpareCategory.objects.all(),
        'server_groups':    SERVER_GROUPS.items(),
        # Opened from a group's "Add" link (?group=storage) — pre-selects it.
        'preset_group':     (request.GET.get('group') or request.POST.get('group') or '').strip(),
    })
 
 
from apps.servers.groups import (  # noqa: E402
    MOTHERBOARD_SPARE_TYPES, SERVER_GROUPS, annotate_empty, empty_reason,
)


def _server_queryset(include_component_search=False):
    """All servers with stock-state annotations plus the per-group Empty
    rule (``is_empty`` — see apps.servers.groups)."""
    latest_txn = InventoryTransaction.objects.filter(
        product=OuterRef('product')
    ).order_by('-created_at')

    queryset = Server.objects.select_related(
        'product', 'brand'
    ).annotate(
        latest_type     = Subquery(latest_txn.values('transaction_type')[:1]),
        latest_location = Subquery(latest_txn.values('store_location')[:1]),
        latest_status   = Subquery(latest_txn.values('stock_status')[:1]),
        latest_client   = Subquery(latest_txn.values('client_name')[:1]),
        latest_invoice  = Subquery(latest_txn.values('invoice_no')[:1]),
        latest_olf_dc   = Subquery(latest_txn.values('olf_dc_number')[:1]),
        latest_out_date = Subquery(latest_txn.values('stock_out_date')[:1]),
    )
    queryset = annotate_empty(queryset)
    if include_component_search:
        queryset = queryset.annotate(component_search=StringAgg(
            Concat(
                Coalesce('components__spare_type', Value('')),
                Value(' '),
                Coalesce('components__part_no', Value('')),
                Value(' '),
                Coalesce('components__alt_part_no', Value('')),
                Value(' '),
                Coalesce('components__serial_no', Value('')),
                Value(' '),
                Coalesce('components__alt_serial_no', Value('')),
                Value(' '),
                Coalesce('components__barcode', Value('')),
                output_field=CharField(),
            ),
            delimiter=' ',
            distinct=True,
        ))
    return queryset.order_by('-created_at')


# ── List ──────────────────────────────────────────────────
def _resolve_group(group):
    """None for the all-groups lists; the slug for a known group; raises
    Http404 for anything else."""
    from django.http import Http404
    if group is None:
        return None
    if group not in SERVER_GROUPS:
        raise Http404('Unknown server group')
    return group


def _group_urls(group):
    """Live / Empty / Sold / Faulty URLs for this group (or for all servers)."""
    from django.urls import reverse
    if group:
        return {
            'live_url': reverse('server_group_list', args=[group]),
            'empty_url': reverse('server_group_empty_list', args=[group]),
            'sold_url': reverse('server_group_out_list', args=[group]),
            'faulty_url': reverse('server_group_faulty_list', args=[group]),
        }
    return {
        'live_url': reverse('server_list'),
        'empty_url': reverse('server_empty_list'),
        'sold_url': reverse('server_out_list'),
        'faulty_url': reverse('server_faulty_list'),
    }


def _group_context(group):
    label = SERVER_GROUPS[group]['label'] if group else 'Servers'
    return {'group': group or '', 'group_label': label, **_group_urls(group)}


def _search_in_stock_servers(q, group=None):
    """In-stock (not sold/frozen) servers, optionally filtered by the same
    search term used by both the Live and Empty tabs, so a search for e.g.
    "r630" can be split into how many are Live vs Empty."""
    servers = _server_queryset(include_component_search=bool(q))
    if group:
        servers = servers.filter(group=group)
    if q:
        servers = apply_search(servers, q, item_lookups(Server) + ['component_search'])
    return _exclude_out_or_frozen(servers)


def _live_empty_counts(q, group=None):
    """(live_count, empty_count) for the current search term, independent of
    pagination — shown together as "N Live · M Empty" on both tabs."""
    base = _search_in_stock_servers(q, group)
    return base.filter(is_empty=False).count(), base.filter(is_empty=True).count()


def _render_server_tab(request, group, empty):
    group = _resolve_group(group)
    q = (request.GET.get('q') or '').strip()
    servers = _search_in_stock_servers(q, group).filter(is_empty=empty)
    live_count, empty_count = _live_empty_counts(q, group)
    context = paginated_list_context(
        request, servers, 'servers',
        spare_categories=SpareCategory.objects.all(),
        brands=Brand.objects.all(),
        active_tab='empty' if empty else 'live',
        live_count=live_count,
        empty_count=empty_count,
        q=q,
        **_group_context(group),
    )
    for server in context['servers']:
        server.empty_reason = empty_reason(server) if server.is_empty else ''
    return render(request, 'servers/server_list.html', context)


def server_list(request, group=None):
    """Live tab — in-stock machines that pass their group's Empty rule
    (e.g. a rack server with a motherboard in stock)."""
    return _render_server_tab(request, group, empty=False)


def server_empty_list(request, group=None):
    """Empty tab — in-stock machines failing their group's Empty rule (see
    apps.servers.groups). Fully derived from live data: mapping the missing
    part back in moves the machine straight back to the Live tab."""
    return _render_server_tab(request, group, empty=True)


def _server_sold_search(qs, q):
    return apply_search(qs, q, item_lookups(Server))


def server_out_list(request, group=None):
    group = _resolve_group(group)
    q = (request.GET.get('q') or '').strip()
    servers = _server_sold_search(_server_queryset().filter(latest_type='OUT'), q)
    if group:
        servers = servers.filter(group=group)
    # Same behaviour as the other sold lists: open on SALE; an explicit empty
    # status ("All statuses") shows everything.
    defaulted = 'status' not in request.GET
    if defaulted:
        servers = servers.filter(latest_status='SALE')

    context = paginated_list_context(
        request, servers.order_by('-latest_out_date', '-id'), 'servers',
        can_stock_return=has_permission(request.user, 'stock_return'),
        can_stock_out=has_permission(request.user, 'stock_out'),
        **_group_context(group),
    )
    if defaulted:
        context['list_filter']['values']['status'] = 'SALE'
        context['list_filter']['active_count'] += 1
    return render(request, 'servers/server_out_list.html', context)


def server_faulty_list(request, group=None):
    group = _resolve_group(group)
    q = (request.GET.get('q') or '').strip()
    servers = _server_sold_search(_server_queryset().filter(latest_status__in=('FAULTY', 'DAMAGED')), q)
    if group:
        servers = servers.filter(group=group)

    return render(request, 'servers/server_out_list.html', paginated_list_context(
        request, servers.order_by('-id'), 'servers',
        status_options=[('FAULTY', 'Faulty'), ('DAMAGED', 'Damaged')], sold=False,
        is_faulty=True,
        can_stock_return=has_permission(request.user, 'stock_return'),
        can_stock_out=has_permission(request.user, 'stock_out'),
        **_group_context(group),
    ))


SERVER_EXPORT_HEADERS = [
    'Sr.No', 'Testing Date', 'Tested by/FE name', 'Machine Type', 'Machine no',
    'System Service Tag No', 'Model', 'Spares Type', 'Part No', 'Alt Part No',
    'Serial No', 'Alt Serial. No', 'Specs', 'Barcode No', 'QTY',
    'Working/Not working', 'Location', 'Reference Location', 'Parent-child Location',
    'Remark(describe exact issue)',
]


def _export_components(server, state):
    """Component rows for a server export: in-stock parts for live / faulty,
    the parts that went out with it for a sold export."""
    if state != 'sold':
        return _in_stock_components(server)
    latest = InventoryTransaction.objects.filter(product=OuterRef('product')).order_by('-created_at', '-id')
    return (server.components.select_related('product', 'product__category')
            .annotate(latest_type=Subquery(latest.values('transaction_type')[:1]))
            .filter(latest_type='OUT').order_by('id'))


def _in_stock_components(server):
    """In-stock components of a server (excludes stocked-out / frozen)."""
    latest = InventoryTransaction.objects.filter(
        product=OuterRef('product')
    ).order_by('-created_at')
    freeze = InventoryFreezeRecord.objects.filter(
        product=OuterRef('product')
    ).order_by('-frozen_at', '-id')
    return (
        server.components
        .select_related('product', 'product__category')
        .annotate(
            latest_type=Subquery(latest.values('transaction_type')[:1]),
            freeze_status=Subquery(freeze.values('status')[:1]),
        )
        .exclude(latest_type='OUT')
        .filter(Q(freeze_status__isnull=True) | ~Q(freeze_status='FROZEN'))
        .order_by('id')
    )


def export_servers(request, state='live'):
    """Grouped XLSX export: each server cabinet followed by its in-stock
    components, in the exact Server import-template layout."""
    from io import BytesIO
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill

    if state not in ('live', 'sold', 'faulty'):
        return JsonResponse({'error': 'Unknown export'}, status=404)
    if not can_export(request.user, state):
        return HttpResponse('You do not have permission to export this list', status=403)
    selected_status = request.GET.get('status', '').strip()
    if state == 'faulty':
        servers = _server_queryset().filter(latest_status__in=('FAULTY', 'DAMAGED'))
        if selected_status in ('FAULTY', 'DAMAGED'):
            servers = servers.filter(latest_status=selected_status)
    elif state == 'sold':
        servers = _server_queryset().filter(latest_type='OUT')
        if selected_status:
            servers = servers.filter(latest_status=selected_status)
    else:
        servers = _exclude_out_or_frozen(_server_queryset())
    server_group = (request.GET.get('group') or '').strip()
    if server_group in SERVER_GROUPS:
        servers = servers.filter(group=server_group)

    wb = Workbook()
    ws = wb.active
    ws.title = 'Servers'
    from apps.categories.exports import tail_columns, tail_values
    ws.append(SERVER_EXPORT_HEADERS + tail_columns(state))
    header_fill = PatternFill(fill_type='solid', fgColor='DCEBFF')
    for cell in ws[1]:
        cell.font = Font(bold=True)
        cell.fill = header_fill

    group = 0
    for server in servers:
        group += 1
        cabinet_serial = server.product.serial_no if server.product else ''
        # Cabinet row
        ws.append([
            group,
            server.testing_date or '',
            server.tested_by or '',
            server.machine_type or '',
            server.machine_no or '',
            '' if server.service_tag_missing else (server.service_tag or ''),
            server.model or '',
            'CABINET',
            server.part_no or '',
            server.alt_part_no or '',
            cabinet_serial,
            server.alt_serial_no or '',
            server.specs or '',
            server.barcode or '',
            server.qty or 1,
            server.status or '',
            server.location or '',
            server.reference_location or '',
            '',  # cabinet has no parent
            server.remark or '',
        ] + tail_values(server, state))
        # In-stock component rows, grouped under the cabinet
        for c in _export_components(server, state):
            if c.product_id == server.product_id or (c.spare_type or '').upper() == 'CABINET':
                continue  # the cabinet itself is already written as the first row
            ws.append([
                group,
                server.testing_date or '',
                server.tested_by or '',
                server.machine_type or '',
                server.machine_no or '',
                '' if server.service_tag_missing else (server.service_tag or ''),
                server.model or '',
                c.spare_type or (c.product.category.name if c.product and c.product.category else ''),
                c.part_no or '',
                c.alt_part_no or '',
                c.serial_no or (c.product.serial_no if c.product else ''),
                c.alt_serial_no or '',
                c.specs or '',
                c.barcode or '',
                c.qty or 1,
                c.working_status or '',
                c.location or server.location or '',
                c.reference_location or '',
                cabinet_serial,  # parent-child → cabinet serial
                c.remark or '',
            ] + tail_values(server, state))

    stream = BytesIO()
    wb.save(stream)
    stream.seek(0)
    response = HttpResponse(
        stream.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = f'attachment; filename="servers-{state}.xlsx"'
    return response
 
 
# ── Components API ────────────────────────────────────────
def server_components(request, server_id):
    """Returns all components with latest transaction info."""
    try:
        server = Server.objects.get(id=server_id)
    except Server.DoesNotExist:
        return JsonResponse({'components': []})
 
    latest_txn = InventoryTransaction.objects.filter(
        product=OuterRef('product')
    ).order_by('-created_at')
 
    comps = server.components.select_related(
        'product', 'product__category'
    ).annotate(
        latest_location = Subquery(latest_txn.values('store_location')[:1]),
        latest_status   = Subquery(latest_txn.values('stock_status')[:1]),
        latest_type     = Subquery(latest_txn.values('transaction_type')[:1]),
        latest_client   = Subquery(latest_txn.values('client_name')[:1]),
        latest_invoice  = Subquery(latest_txn.values('invoice_no')[:1]),
        latest_olf_dc   = Subquery(latest_txn.values('olf_dc_number')[:1]),
        latest_out_date = Subquery(latest_txn.values('stock_out_date')[:1]),
    ).order_by('spare_type')
 
    data = []
    for c in comps:
        is_out = (c.latest_type == 'OUT')
        data.append({
            'id':          c.id,
            'product_id':  c.product.id,
            'spare_type':  c.spare_type or '',
            'part_no':     c.part_no    or '',
            'alt_part_no': c.alt_part_no or '',
            'serial_no':   c.serial_no  or c.product.serial_no,
            'alt_serial_no': c.alt_serial_no or '',
            'specs':       c.specs      or '',
            'barcode':     c.barcode    or '',
            'qty':         c.qty,
            'working_status': c.working_status or '',
            'location':    c.location   or '',
            'remark':      c.remark     or '',
            'store':       c.latest_location or '-',
            'status':      c.latest_status   or '-',
            'is_out':      is_out,
            'client':      c.latest_client   or '',
            'invoice':     c.latest_invoice  or '',
            'olf_dc':      c.latest_olf_dc   or '',
            'out_date':    str(c.latest_out_date) if c.latest_out_date else '',
        })
 
    return JsonResponse({'components': data, 'server_model': server.model})
 
 
# ── Add component to existing server ─────────────────────
def add_server_component_view(request):
    if request.method == 'POST':
        try:
            server_id = request.POST.get('server_id')
            server    = Server.objects.get(id=server_id)
 
            comp_fields = [
                'spare_type', 'brand', 'model',
                'part_no', 'alt_part_no',
                'serial_no', 'alt_serial_no',
                'specs', 'barcode', 'qty',
                'working_status', 'location',
                'reference_location', 'parent_child_location', 'remark',
            ]
 
            lists = {f: request.POST.getlist(f'comp_{f}[]') for f in comp_fields}
            total = len(lists['serial_no'])
            added = 0
 
            last_txn = InventoryTransaction.objects.filter(
                product=server.product
            ).order_by('-created_at').first()
 
            store_location = last_txn.store_location if last_txn else 'WH1'
            stock_status   = last_txn.stock_status   if last_txn else 'LIVE'
 
            for i in range(total):
                barcode = lists['barcode'][i].strip().upper() if i < len(lists['barcode']) else ''
                serial  = lists['serial_no'][i].strip().upper() if i < len(lists['serial_no']) else ''
 
                if not barcode and not serial:
                    continue
 
                # duplicate barcode check
                if barcode:
                    from apps.categories.models import Spare
                    if Spare.objects.filter(barcode=barcode).exists():
                        return JsonResponse({'success': False, 'error': f'Barcode already exists: {barcode}'})
 
                row = {}
                for f in comp_fields:
                    try:
                        row[f] = lists[f][i]
                    except IndexError:
                        row[f] = ''
 
                component = add_server_component(server, row, store_location, stock_status)
                _mark_latest_stock_in_user(component.product, request.user)
                added += 1
 
            return JsonResponse({'success': True, 'added': added})
 
        except Server.DoesNotExist:
            return JsonResponse({'success': False, 'error': 'Server not found'})
        except Exception as e:
            return JsonResponse({'success': False, 'error': str(e), 'trace': traceback.format_exc()})
 
    return JsonResponse({'success': False})
 
 
# ── Inline edit ───────────────────────────────────────────
def update_server_field(request):
    ALLOWED = ['remark']
 
    if request.method == 'POST':
        srv_id = request.POST.get('id')
        field  = request.POST.get('field')
        value  = request.POST.get('value')
 
        if field not in ALLOWED:
            return JsonResponse({'success': False, 'error': 'Invalid field'})
 
        try:
            srv = Server.objects.get(id=srv_id)
            setattr(srv, field, value)
            srv.save()
            return JsonResponse({'success': True})
        except Server.DoesNotExist:
            return JsonResponse({'success': False, 'error': 'Not found'})
 
    return JsonResponse({'success': False})
 
