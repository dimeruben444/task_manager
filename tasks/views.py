# tasks/views.py
from django.shortcuts import get_object_or_404, redirect
from django.views.generic import UpdateView, DeleteView, View
from django.contrib.auth.mixins import LoginRequiredMixin
from django.urls import reverse_lazy
from django.http import JsonResponse
from .models import Task, Board, Tag
from .forms import TaskForm
from boards.models import Notification  # Importamos para generar la notificación

from django.views.decorators.http import require_POST
from django.views.decorators.csrf import csrf_protect
from django.contrib.auth.decorators import login_required
from django.db.models import Q

from django.utils import timezone
from datetime import timedelta
import json

from django.template.loader import render_to_string


import io
from django.views.decorators.http import require_GET
from django.core.management import call_command
from django.http import JsonResponse, HttpResponseForbidden
from django.conf import settings


# Valores predeterminados de urgencia e importancia al mover a cada cuadrante activo
QUADRANT_DEFAULTS = {
    'Q1': {'urgency': 4, 'importance': 4},  # Hacer ahora (Urgente e Importante)
    'Q2': {'urgency': 1, 'importance': 4},  # Planificar (Importante, No Urgente)
    'Q3': {'urgency': 4, 'importance': 1},  # Delegar (Urgente, No Importante)
    'Q4': {'urgency': 1, 'importance': 1},  # Eliminar (No Urgente, No Importante)
}


# 1. Cambiar estado completada / pendiente (Soporte AJAX)
class ToggleTaskDoneView(LoginRequiredMixin, View):
    def post(self, request, pk):
        task = get_object_or_404(
            Task.objects.filter(
                Q(created_by=request.user) |
                Q(assigned_to=request.user) |
                Q(board__owner=request.user) |
                Q(board__members=request.user)  
            ).distinct(),
            pk=pk
        )
        
        print(f"⚡ ANTES DEL TOGGLE -> Tarea: {task.title} | is_completed actual: {task.is_completed}")
        
        # Invertimos directamente el estado en el servidor sin depender de lo que envíe el JS
        task.is_completed = not task.is_completed
        task.save()

        return JsonResponse({
            'status': 'success',
            'is_completed': task.is_completed,
            'task_id': task.id
        })


class TaskUpdateView(LoginRequiredMixin, UpdateView):
    model = Task
    form_class = TaskForm
    pk_url_kwarg = 'pk'

    def get_queryset(self):
        # PERMISOS: Permite abrir/editar el modal si es el creador, si está asignado,
        # o si es propietario/miembro del tablero
        return Task.objects.filter(
            Q(created_by=self.request.user) |
            Q(assigned_to=self.request.user) |
            Q(board__owner=self.request.user) |
            Q(board__members=self.request.user)
        ).distinct()

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['user'] = self.request.user
        if hasattr(self.object, 'board') and self.object.board:
            kwargs['current_board'] = self.object.board
        return kwargs

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()

        is_ajax = (
            request.headers.get('x-requested-with') == 'XMLHttpRequest' or
            request.META.get('HTTP_X_REQUESTED_WITH') == 'XMLHttpRequest' or
            request.accepts('application/json')
        )

        # Si viene del Drag & Drop (solo envía urgencia e importancia, sin título)
        if is_ajax and 'title' not in request.POST:
            urgency = request.POST.get('urgency')
            importance = request.POST.get('importance')

            if urgency is not None and importance is not None:
                self.object.urgency = int(urgency)
                self.object.importance = int(importance)

                # Mantener datos existentes para pasar la validación
                data = {
                    'title': self.object.title,
                    'urgency': self.object.urgency,
                    'importance': self.object.importance,
                    'due_date': self.object.due_date,
                    'description': self.object.description or '',
                    'board': self.object.board.id if self.object.board else '',
                    'tags': list(self.object.tags.values_list('id', flat=True)),
                }

                kwargs = self.get_form_kwargs()
                kwargs['data'] = data
                kwargs['instance'] = self.object
                form = self.get_form_class()(**kwargs)

                if form.is_valid():
                    return self.form_valid(form)
                else:
                    return self.form_invalid(form)

        # Para solicitudes normales de edición de formulario
        kwargs = self.get_form_kwargs()
        kwargs['data'] = request.POST
        kwargs['files'] = request.FILES
        kwargs['instance'] = self.object
        form = self.get_form_class()(**kwargs)

        if form.is_valid():
            return self.form_valid(form)
        else:
            return self.form_invalid(form)
        
    def form_valid(self, form):
        task = form.save(commit=False)
        
        # Preservar el tablero original si venía vacío o bloqueado
        if not task.board_id and self.object.board_id:
            task.board_id = self.object.board_id

        if form.cleaned_data.get('reminder_enabled'):
            task.email_notification_sent = False

        # RESTRICCIÓN DE NEGOCIO POR FECHA
        date_blocked = False
        if task.due_date:
            today = timezone.now().date()
            due_date = task.due_date.date() if hasattr(task.due_date, 'date') else task.due_date
            days_left = (due_date - today).days

            if days_left <= 2 and int(task.urgency or 4) <= 2:
                task.urgency = 3
                date_blocked = True

        urgency = int(task.urgency or 4)
        importance = int(task.importance or 4)

        if urgency >= 3 and importance >= 3:
            task.quadrant = 'Q1'
        elif urgency <= 2 and importance >= 3:
            task.quadrant = 'Q2'
        elif urgency >= 3 and importance <= 2:
            task.quadrant = 'Q3'
        else:
            task.quadrant = 'Q4'

        task.save()
        form.save_m2m()

        # DISPARAR NOTIFICACIÓN DE 'task_updated' DE FORMA CONTROLADA
        # 1. Obtenemos los asignados excluyendo al usuario que edita la tarea
        assigned_users = task.assigned_to.exclude(id=self.request.user.id)
        
        for recipient in assigned_users:
            # 2. Si este usuario recibe hoy una asignación, no le enviamos también 'task_updated'
            # para evitar notificaciones dobles
            has_recent_assignment = Notification.objects.filter(
                recipient=recipient,
                target_task=task,
                notification_type='task_assigned',
                is_read=False
            ).exists()

            if not has_recent_assignment:
                Notification.objects.get_or_create(
                    recipient=recipient,
                    target_task=task,
                    notification_type='task_updated',
                    is_read=False,
                    defaults={
                        'actor': self.request.user,
                        'verb': f"ha actualizado la tarea '{task.title}'",
                        'target_board': task.board
                    }
                )

        is_ajax = (
            self.request.headers.get('x-requested-with') == 'XMLHttpRequest' or
            self.request.META.get('HTTP_X_REQUESTED_WITH') == 'XMLHttpRequest' or
            self.request.accepts('application/json')
        )

        if is_ajax:
            try:
                card_html = render_to_string(
                    '_includes/tasks/_task_card.html',
                    {'task': task, 'request': self.request},
                    request=self.request
                )

                return JsonResponse({
                    'status': 'success',
                    'task_id': task.id,
                    'quadrant': task.quadrant,
                    'card_html': card_html,
                    'date_restriction_applied': date_blocked
                })
            except Exception as e:
                # Captura el error exacto de Python y lo envía al JS en lugar de dar 500
                import traceback
                print("--- ERROR AL RENDERIZAR TARJETA PARA PERSONA B ---")
                traceback.print_exc()
                return JsonResponse({
                    'status': 'error',
                    'message': f"Error al renderizar tarjeta: {str(e)}"
                }, status=400)

        return super().form_valid(form)

    def form_invalid(self, form):
        is_ajax = (
            self.request.headers.get('x-requested-with') == 'XMLHttpRequest' or
            self.request.META.get('HTTP_X_REQUESTED_WITH') == 'XMLHttpRequest' or
            self.request.accepts('application/json')
        )
        if is_ajax:
            return JsonResponse({
                'status': 'error',
                'errors': form.errors.get_json_data()
            }, status=400)
        return super().form_invalid(form)


# 3. Eliminar Tarea
class TaskDeleteView(LoginRequiredMixin, DeleteView):
    model = Task
    pk_url_kwarg = 'pk'

    def get_queryset(self):
        return Task.objects.filter(
            Q(created_by=self.request.user) | Q(board__owner=self.request.user)
        ).distinct()

    def get_success_url(self):
        return self.request.META.get('HTTP_REFERER', reverse_lazy('dashboard'))


# 4. Crear tarea rápida desde el cuadrante 
@login_required
@require_POST
def quick_create_task(request):
    title = request.POST.get('title', '').strip()
    urgency = request.POST.get('urgency', 1)
    importance = request.POST.get('importance', 1)
    board_id = request.POST.get('board')
    tag_ids = request.POST.getlist('tags')

    if title:
        board = None
        if board_id:
            board = Board.objects.filter(
                Q(id=board_id) & (Q(owner=request.user) | Q(members=request.user))
            ).distinct().first()

        task = Task.objects.create(
            created_by=request.user,
            title=title,
            urgency=int(urgency),
            importance=int(importance),
            board=board
        )
        if tag_ids:
            task.tags.set(Tag.objects.filter(id__in=tag_ids, created_by=request.user))

    return redirect(request.META.get('HTTP_REFERER', 'dashboard'))


# 5. Mover tarea mediante Drag & Drop (SortableJS)

@login_required
@csrf_protect
@require_POST
def update_task_position(request):
    try:
        data = json.loads(request.body)
        task_id = data.get('task_id')
        target_quadrant = data.get('target_quadrant')

        if not task_id or not target_quadrant:
            return JsonResponse({'status': 'error', 'message': 'Parámetros incompletos'}, status=400)

        task = get_object_or_404(
            Task.objects.filter(
                Q(created_by=request.user) |
                Q(assigned_to=request.user) |
                Q(board__owner=request.user) |
                Q(board__members=request.user)
            ).distinct(),
            pk=task_id
        )

        date_blocked = False

        if target_quadrant == 'DONE':
            task.is_completed = True
            task.quadrant = 'DONE'
        elif target_quadrant in QUADRANT_DEFAULTS:
            task.is_completed = False
            defaults = QUADRANT_DEFAULTS[target_quadrant]
            urgency = defaults['urgency']
            importance = defaults['importance']

            # Comprobar si la fecha límite fuerza urgencia (<= 2 días)
            if task.due_date:
                time_left = task.due_date - timezone.now()
                if time_left <= timedelta(days=2) and urgency <= 2:
                    urgency = 4
                    date_blocked = True

            task.urgency = urgency
            task.importance = importance
            task.quadrant = task.calculate_quadrant()
        else:
            return JsonResponse({'status': 'error', 'message': 'Cuadrante no válido'}, status=400)

        task.save(update_fields=['is_completed', 'quadrant', 'urgency', 'importance', 'updated_at'])

        card_html = render_to_string(
            '_includes/tasks/_task_card.html',
            {'task': task, 'request': request},
            request=request
        )

        return JsonResponse({
            'status': 'success',
            'task_id': task.id,
            'quadrant': task.quadrant,
            'is_completed': task.is_completed,
            'card_html': card_html,
            'date_restriction_applied': date_blocked
        })

    except json.JSONDecodeError:
        return JsonResponse({'status': 'error', 'message': 'JSON no válido'}, status=400)
    except Exception as e:
        return JsonResponse({'status': 'error', 'message': str(e)}, status=500)


# 6. Vaciar tareas completadas
@login_required
def clear_completed_tasks(request):
    if request.method == 'POST':
        time_filter = request.POST.get('time_filter', 'all')
        
        base_tasks = Task.objects.filter(
            Q(created_by=request.user) |
            Q(assigned_to=request.user) |
            Q(board__owner=request.user),
            is_completed=True
        )

        if time_filter == 'today':
            today = timezone.now().date()
            base_tasks = base_tasks.filter(updated_at__date=today)
        elif time_filter == 'week':
            seven_days_ago = timezone.now() - timedelta(days=7)
            base_tasks = base_tasks.filter(updated_at__gte=seven_days_ago)

        task_ids = base_tasks.values_list('id', flat=True).distinct()
        Task.objects.filter(id__in=task_ids).delete()

    return redirect('dashboard')


@login_required
def search_tasks_api(request):
    query = request.GET.get('q', '').strip()
    if len(query) < 2:
        return JsonResponse({'results': []})

    tasks = Task.objects.filter(
        created_by=request.user,
        title__icontains=query
    )[:10]

    results = []
    for task in tasks:
        results.append({
            'id': task.id,
            'title': task.title,
            'is_completed': task.is_completed,
            'quadrant': str(task.quadrant or 'Q1'),
        })

    return JsonResponse({'results': results})

from django.http import JsonResponse
from django.shortcuts import render
from django.contrib.auth.decorators import login_required
from django.views.decorators.cache import never_cache
from .models import Notification  # Ajusta según tu modelo

@login_required
@never_cache
def unread_notifications_count(request):
    """Devuelve el número de notificaciones no leídas del usuario actual."""
    from boards.models import Notification
    count = Notification.objects.filter(recipient=request.user, is_read=False).count()
    return JsonResponse({'unread_count': count})


@login_required
@never_cache
def notifications_list_html(request):
    """Devuelve la lista parcial en HTML de las notificaciones sin recargar la página."""
    from boards.models import Notification
    notifications = (
        Notification.objects.filter(recipient=request.user, is_read=False)
        .exclude(notification_type='invitation', invitation__status__in=['accepted', 'rejected'])
        .select_related('actor', 'target_board', 'target_task', 'invitation')
        .order_by('-created_at')[:10]
    )
    return render(request, 'partials/_notifications_list.html', {
        'notifications': notifications,
        'notifications_list': notifications,
    })


import threading
from django.db import close_old_connections

def _run_send_reminders_background():
    try:
        close_old_connections()
        call_command('send_reminders')
    except Exception as e:
        print(f"Error en cron send_reminders: {e}")
    finally:
        close_old_connections()


@require_GET
def healthcheck_ping(request):
    """Endpoint ligero para mantener despierto el contenedor de Render sin sobrecarga."""
    return JsonResponse({'status': 'alive'})


@require_GET
def trigger_email_reminders(request):
    token = request.GET.get('token', '')
    expected_token = getattr(settings, 'CRON_SECRET_TOKEN', None)

    if not expected_token or token != expected_token:
        return HttpResponseForbidden("Acceso denegado: token inválido.")

    worker = threading.Thread(target=_run_send_reminders_background, daemon=True)
    worker.start()

    return JsonResponse({
        'status': 'queued',
        'message': 'Proceso de recordatorios iniciado en segundo plano.'
    }, status=202)


@login_required
@require_POST
def create_tag_api(request):
    try:
        data = json.loads(request.body)
        name = data.get('name', '').strip()
        color = data.get('color', '#3b82f6').strip()

        if not name:
            return JsonResponse({'status': 'error', 'message': 'El nombre es obligatorio'}, status=400)

        tag, created = Tag.objects.get_or_create(
            name__iexact=name,
            created_by=request.user,
            defaults={'name': name[:30], 'color': color}
        )
        if not created and tag.color != color:
            tag.color = color
            tag.save(update_fields=['color'])

        return JsonResponse({
            'status': 'success',
            'tag': {'id': tag.id, 'name': tag.name, 'color': tag.color}
        })
    except Exception as e:
        return JsonResponse({'status': 'error', 'message': str(e)}, status=400)


@login_required
@require_POST
def delete_tag_api(request, pk):
    tag = get_object_or_404(Tag, pk=pk, created_by=request.user)
    tag.delete()
    return JsonResponse({'status': 'success'})