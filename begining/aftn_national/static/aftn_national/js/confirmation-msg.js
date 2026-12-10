'use strict';

(() => {
    const button = document.querySelector('.confirmation-msg__button');
    if (!button) return;

    const control = button.parentElement;
    const tooltip = document.getElementById('confirmation-msg-tooltip');
    const dismissedClass = 'confirmation-msg--tooltip-dismissed';
    const statusUrl = control.dataset.statusUrl;
    const csrfToken = control.dataset.csrfToken;
    const labels = {
        checking: 'Проверка состояния автоподтверждения',
        stopped: 'Подтверждение выкл',
        starting: 'Запуск',
        running: 'Подтверждение вкл',
        stopping: 'Остановка',
        error: 'Ошибка автоподтверждения',
        unavailable: 'Статус автоподтверждения недоступен',
    };
    let status = { state: 'checking', active: false };
    let changing = false;
    let stoppingRequested = false;
    let actionMessage = '';

    function render() {
        const state = stoppingRequested && status.active ? 'stopping' : status.state;
        const unavailable = state === 'checking' || state === 'unavailable';
        button.setAttribute('aria-checked', String(state === 'running'));
        button.setAttribute('aria-disabled', String(!csrfToken || changing || unavailable || state === 'stopping'));
        control.dataset.state = state;
        tooltip.textContent = actionMessage ? labels[state] + '. ' + actionMessage : labels[state];
    }

    function showUnavailable() {
        status = { state: 'unavailable', active: false };
        stoppingRequested = false;
        render();
    }

    if (typeof EventSource === 'undefined') {
        showUnavailable();
        return;
    }

    const events = new EventSource(control.dataset.eventsUrl);
    events.addEventListener('status', (event) => {
        status = JSON.parse(event.data);
        if (!status.active || status.state === 'stopping') stoppingRequested = false;
        actionMessage = '';
        render();
    });
    events.addEventListener('error', showUnavailable);

    button.addEventListener('click', async () => {
        if (button.getAttribute('aria-disabled') === 'true') return;
        const enabled = !status.active;
        changing = true;
        stoppingRequested = !enabled;
        actionMessage = '';
        control.classList.remove(dismissedClass);
        render();
        try {
            const response = await fetch(statusUrl, {
                method: 'POST',
                headers: { 'X-CSRFToken': csrfToken },
                body: new URLSearchParams({ enabled: String(enabled) }),
            });
            if (!response.ok) {
                stoppingRequested = false;
                actionMessage = 'Сервер не принял команду';
            }
        } catch {
            stoppingRequested = false;
            actionMessage = 'Ответ на команду не получен';
        } finally {
            changing = false;
            render();
        }
    });

    button.addEventListener('keydown', (event) => {
        if (event.key === 'Escape') {
            control.classList.add(dismissedClass);
        }
    });
    button.addEventListener('blur', () => control.classList.remove(dismissedClass));
    control.addEventListener('pointerenter', () => control.classList.remove(dismissedClass));
})();
