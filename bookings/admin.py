from django.contrib import admin
from django.contrib import messages

from .models import Booking, BookingItem, BookingStatusLog, Payment, Notification, GatewayOrder, PaymentWebhookEvent


class BookingItemInline(admin.TabularInline):
    model = BookingItem
    extra = 0
    readonly_fields = ('item_type', 'item_name', 'price', 'test', 'package')


class PaymentInline(admin.TabularInline):
    model = Payment
    extra = 0
    readonly_fields = (
        'payment_id',
        'payment_type',
        'amount',
        'payment_mode',
        'status',
        'gateway_transaction_id',
        'receipt_number',
        'offline_payment_reference',
        'recorded_by_partner',
        'gateway',
        'failure_reason',
        'created_at',
    )


class BookingStatusLogInline(admin.TabularInline):
    """Audit trail is append-only — visible, never editable."""
    model = BookingStatusLog
    extra = 0
    can_delete = False
    readonly_fields = ('created_at', 'from_status', 'to_status', 'actor', 'actor_role', 'notes', 'metadata')

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(Booking)
class BookingAdmin(admin.ModelAdmin):
    list_display = (
        'booking_id',
        'group_ref',
        'patient_name',
        'partner',
        'service_mode',
        'booking_date',
        'total_amount',
        'advance_amount_paid',
        'balance_amount_due',
        'booking_status',
        'payment_status',
        'created_at',
    )
    list_filter = (
        'booking_status',
        'payment_status',
        'service_mode',
        'partner',
        'booking_date',
    )
    search_fields = (
        'booking_id',
        'group_ref',
        'patient_name',
        'patient_phone',
        'user__phone_number',
        'partner__centre_name',
    )
    inlines = [BookingItemInline, PaymentInline, BookingStatusLogInline]
    ordering = ('-created_at',)
    readonly_fields = (
        'booking_id',
        'advance_amount_due',
        'balance_amount_due',
        'created_at',
        'updated_at',
        'confirmed_at',
        'completed_at',
    )


@admin.register(Payment)
class PaymentAdmin(admin.ModelAdmin):
    list_display = (
        'payment_id',
        'booking',
        'payment_type',
        'amount',
        'payment_mode',
        'status',
        'receipt_number',
        'recorded_by_partner',
        'created_at',
    )
    list_filter = ('payment_type', 'payment_mode', 'status', 'gateway', 'recorded_by_partner', 'created_at')
    search_fields = ('payment_id', 'booking__booking_id', 'receipt_number', 'gateway_transaction_id', 'gateway_order__order_id')
    raw_id_fields = ('booking', 'gateway_order', 'refund_of')
    ordering = ('-created_at',)
    actions = ['retry_gateway_refund']

    @admin.action(description='Retry failed / pending gateway refunds')
    def retry_gateway_refund(self, request, queryset):
        from .payments import issue_gateway_refund
        done = 0
        for refund in queryset.filter(payment_type='REFUND', status__in=('FAILED', 'INITIATED')).exclude(gateway=''):
            if issue_gateway_refund(refund.pk, retry=True).status != 'FAILED':
                done += 1
        messages.info(request, f"{done} refund(s) sent to the gateway.")


@admin.register(GatewayOrder)
class GatewayOrderAdmin(admin.ModelAdmin):
    list_display = ('order_id', 'purpose', 'booking', 'group_ref', 'amount', 'status', 'payment_method', 'gateway_payment_id', 'attempts', 'created_at')
    list_filter = ('status', 'purpose', 'payment_method', 'created_at')
    search_fields = ('order_id', 'gateway_payment_id', 'refund_id', 'booking__booking_id', 'group_ref', 'user__phone_number')
    readonly_fields = [f.name for f in GatewayOrder._meta.fields]
    ordering = ('-created_at',)
    actions = ['reconcile']

    def has_add_permission(self, request):
        return False

    @admin.action(description='Reconcile with Razorpay (settle captured payments)')
    def reconcile(self, request, queryset):
        from .payments import reconcile_order
        settled = sum(1 for o in queryset.filter(status=GatewayOrder.CREATED) if reconcile_order(o).status != GatewayOrder.CREATED)
        messages.info(request, f"{settled} order(s) settled.")


@admin.register(PaymentWebhookEvent)
class PaymentWebhookEventAdmin(admin.ModelAdmin):
    list_display = ('event_id', 'event', 'processed_at', 'error', 'received_at')
    list_filter = ('event', 'received_at')
    search_fields = ('event_id',)
    readonly_fields = [f.name for f in PaymentWebhookEvent._meta.fields]

    def has_add_permission(self, request):
        return False


@admin.register(Notification)
class NotificationAdmin(admin.ModelAdmin):
    list_display = ('user', 'notification_type', 'title', 'is_read', 'created_at')
    list_filter = ('notification_type', 'is_read', 'created_at')
    search_fields = ('user__phone_number', 'title', 'message')
    ordering = ('-created_at',)

