(function () {
	'use strict';

	function syncClassicPhoneVisibility() {
		var container = document.getElementById('wc-codi-classic-fields');
		var phoneWrap = document.getElementById('wc-codi-phone-wrap');
		if (!container || !phoneWrap) {
			return;
		}
		var checked = container.querySelector('input[name="codi_mode"]:checked');
		var isPush = checked && checked.value === 'pn';
		phoneWrap.style.display = isPush ? '' : 'none';
	}

	document.addEventListener('change', function (event) {
		if (event.target && event.target.name === 'codi_mode') {
			syncClassicPhoneVisibility();
		}
	});

	if (document.readyState === 'loading') {
		document.addEventListener('DOMContentLoaded', syncClassicPhoneVisibility);
	} else {
		syncClassicPhoneVisibility();
	}

	var statusBox = document.getElementById('wc-codi-status-box');
	if (!statusBox) {
		return;
	}

	var pollUrl = statusBox.getAttribute('data-poll-url') || '';
	var initialOrderStatus = (statusBox.getAttribute('data-order-status') || '').toLowerCase();
	var expiresAt = parseInt(statusBox.getAttribute('data-expires-at') || '0', 10) || 0;
	var pollInterval = parseInt(statusBox.getAttribute('data-poll-interval') || '3000', 10) || 3000;

	var badgeEl = document.getElementById('wc-codi-status-badge');
	var countdownEl = document.getElementById('wc-codi-countdown');
	var countdownWrap = document.getElementById('wc-codi-countdown-wrap');
	var pendingEl = document.getElementById('wc-codi-pending-instructions');
	var liveMsgEl = document.getElementById('wc-codi-live-message');
	var retryWrap = document.getElementById('wc-codi-retry-wrap');

	var timerHandle = null;
	var pollHandle = null;
	var stopped = false;

	function formatRemaining(seconds) {
		var safe = Math.max(0, seconds);
		var mins = Math.floor(safe / 60);
		var secs = safe % 60;
		return (mins < 10 ? '0' : '') + mins + ':' + (secs < 10 ? '0' : '') + secs;
	}

	function updateCountdown() {
		if (!countdownEl || expiresAt <= 0) {
			return;
		}
		var nowSec = Math.floor(Date.now() / 1000);
		var remaining = expiresAt - nowSec;
		countdownEl.textContent = formatRemaining(remaining);
	}

	function setBadge(variantClass, text) {
		if (!badgeEl) {
			return;
		}
		badgeEl.className = 'wc-codi-badge ' + variantClass;
		badgeEl.textContent = text;
	}

	function setLiveMessage(text) {
		if (!liveMsgEl) {
			return;
		}
		liveMsgEl.textContent = text;
	}

	function stopTimers() {
		stopped = true;
		if (timerHandle !== null) {
			window.clearInterval(timerHandle);
			timerHandle = null;
		}
		if (pollHandle !== null) {
			window.clearTimeout(pollHandle);
			pollHandle = null;
		}
	}

	function handleStatusPayload(data) {
		if (!data || typeof data !== 'object') {
			return false;
		}

		var orderStatus = String(data.orderStatus || '').toLowerCase();
		var codiStatus = String(data.codiStatus || '').toUpperCase();
		var needsReview = Boolean(data.needsReview);
		var txId = String(data.transactionId || '');
		var reviewReason = String(data.reviewReason || '');

		if (orderStatus === 'processing' || orderStatus === 'completed') {
			stopTimers();
			setBadge('wc-codi-badge--paid', 'Pago CoDi confirmado');
			if (pendingEl) {
				pendingEl.style.display = 'none';
			}
			if (countdownWrap) {
				countdownWrap.style.display = 'none';
			}
			if (retryWrap) {
				retryWrap.style.display = 'none';
			}
			var confirmText = txId
				? 'Pago confirmado correctamente. Transacción: ' + txId + '.'
				: 'Pago confirmado correctamente.';
			if (data.folio) {
				confirmText += ' Folio: ' + String(data.folio) + '.';
			}
			setLiveMessage(confirmText);

			var confirmEvent = new CustomEvent('codiGwPaymentConfirmed', {
				cancelable: true,
				detail: data
			});
			document.dispatchEvent(confirmEvent);

			if (!confirmEvent.defaultPrevented) {
				window.setTimeout(function () {
					window.location.reload();
				}, 1500);
			}
			return true;
		}

		if (orderStatus === 'on-hold' || needsReview || codiStatus === 'REVIEW_REQUIRED') {
			stopTimers();
			setBadge('wc-codi-badge--review', 'Pago en revisión manual');
			if (pendingEl) {
				pendingEl.style.display = 'none';
			}
			if (countdownWrap) {
				countdownWrap.style.display = 'none';
			}
			var reviewText = 'Tu pago fue recibido con una observación (' + (reviewReason || 'REVIEW_REQUIRED') + ') y está en revisión manual.';
			if (txId) {
				reviewText += ' Transacción: ' + txId + '.';
			}
			setLiveMessage(reviewText);
			document.dispatchEvent(new CustomEvent('codiGwPaymentReviewRequired', { detail: data }));
			return true;
		}

		if (codiStatus === 'EXPIRED' || orderStatus === 'cancelled' || orderStatus === 'failed') {
			stopTimers();
			setBadge('wc-codi-badge--expired', 'Cobro CoDi expirado');
			if (pendingEl) {
				pendingEl.style.display = 'none';
			}
			if (countdownWrap) {
				countdownWrap.style.display = 'none';
			}
			if (retryWrap && orderStatus !== 'cancelled') {
				retryWrap.style.display = '';
			}
			setLiveMessage('El cobro CoDi ha expirado antes de recibir confirmación.');
			return true;
		}

		return false;
	}

	function pollOnce() {
		if (stopped || !pollUrl) {
			return;
		}

		window.fetch(pollUrl, {
			method: 'GET',
			credentials: 'same-origin',
			cache: 'no-store',
			headers: {
				'Accept': 'application/json'
			}
		})
			.then(function (resp) {
				if (!resp.ok) {
					return null;
				}
				return resp.json();
			})
			.then(function (data) {
				var terminal = handleStatusPayload(data);
				if (!terminal && !stopped) {
					pollHandle = window.setTimeout(pollOnce, pollInterval);
				}
			})
			.catch(function () {
				if (!stopped) {
					pollHandle = window.setTimeout(pollOnce, pollInterval);
				}
			});
	}

	if (initialOrderStatus === 'pending' || initialOrderStatus === 'failed') {
		if (expiresAt > 0 && countdownEl) {
			updateCountdown();
			timerHandle = window.setInterval(updateCountdown, 1000);
		}
		if (pollUrl) {
			pollHandle = window.setTimeout(pollOnce, pollInterval);
		}
	}
})();
