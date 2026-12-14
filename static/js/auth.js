document.addEventListener('DOMContentLoaded', function () {
    const form = document.getElementById('register-form');
    const submitBtn = document.getElementById('register-submit-btn');
    let isSubmitting = false;

    if (form && submitBtn) {
        form.addEventListener('submit', function (e) {
            if (isSubmitting) {
                e.preventDefault();
                return;
            }
            if (!form.checkValidity()) {
                return;
            }
            isSubmitting = true;
            submitBtn.disabled = true;
            const loadingText = submitBtn.dataset.loadingText || 'Procesando...';
            submitBtn.innerHTML = `<span class="spinner-border spinner-border-sm me-2" role="status" aria-hidden="true"></span>${loadingText}`;
        });
    }
});