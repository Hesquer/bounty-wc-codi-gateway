(function () {
	'use strict';

	if (
		!window.wp ||
		!window.wp.element ||
		!window.wc ||
		!window.wc.wcBlocksRegistry ||
		!window.wc.wcSettings
	) {
		return;
	}

	var createElement = window.wp.element.createElement;
	var useState = window.wp.element.useState;
	var useEffect = window.wp.element.useEffect;
	var decodeEntities = (window.wp.htmlEntities && window.wp.htmlEntities.decodeEntities)
		? window.wp.htmlEntities.decodeEntities
		: function (value) {
			return value;
		};
	var registerPaymentMethod = window.wc.wcBlocksRegistry.registerPaymentMethod;
	var getSetting = window.wc.wcSettings.getSetting;

	var settings = getSetting('codi_pey_data', {});
	var defaultLabel = 'Pago con CoDi (QR o Notificación Push)';
	var labelText = decodeEntities(settings.title || defaultLabel);

	function Label() {
		return createElement(
			'span',
			{ className: 'wc-codi-blocks-label' },
			labelText
		);
	}

	function CodiContent(props) {
		var initialMode = settings.defaultMode === 'pn' ? 'pn' : 'qr';
		var modeState = useState(initialMode);
		var mode = modeState[0];
		var setMode = modeState[1];

		var phoneState = useState('');
		var phone = phoneState[0];
		var setPhone = phoneState[1];

		var onPaymentSetup = props.eventRegistration && props.eventRegistration.onPaymentSetup;
		var responseTypes = props.emitResponse && props.emitResponse.responseTypes;

		useEffect(
			function () {
				if (typeof onPaymentSetup !== 'function' || !responseTypes) {
					return undefined;
				}

				var unsubscribe = onPaymentSetup(function () {
					if (mode === 'pn') {
						var cleanedPhone = String(phone || '').replace(/\D+/g, '');
						if (!/^[0-9]{10}$/.test(cleanedPhone)) {
							return {
								type: responseTypes.ERROR,
								message: 'Ingresa un número celular válido de 10 dígitos para recibir la notificación push CoDi.'
							};
						}
						return {
							type: responseTypes.SUCCESS,
							meta: {
								paymentMethodData: {
									codi_mode: 'pn',
									codi_phone: cleanedPhone
								}
							}
						};
					}

					return {
						type: responseTypes.SUCCESS,
						meta: {
							paymentMethodData: {
								codi_mode: 'qr',
								codi_phone: ''
							}
						}
					};
				});

				return unsubscribe;
			},
			[mode, phone, onPaymentSetup, responseTypes]
		);

		var descriptionText = decodeEntities(settings.description || '');

		return createElement(
			'div',
			{ className: 'wc-codi-blocks-content' },
			descriptionText
				? createElement('p', { className: 'wc-codi-description' }, descriptionText)
				: null,
			createElement(
				'div',
				{ className: 'wc-codi-mode-group', role: 'radiogroup', 'aria-label': 'Modo de pago CoDi' },
				createElement(
					'label',
					{ className: 'wc-codi-mode-option' },
					createElement('input', {
						type: 'radio',
						name: 'wc_codi_blocks_mode',
						value: 'qr',
						checked: mode === 'qr',
						onChange: function () {
							setMode('qr');
						}
					}),
					createElement('span', null, 'Código QR CoDi (escanea desde tu app bancaria)')
				),
				createElement(
					'label',
					{ className: 'wc-codi-mode-option' },
					createElement('input', {
						type: 'radio',
						name: 'wc_codi_blocks_mode',
						value: 'pn',
						checked: mode === 'pn',
						onChange: function () {
							setMode('pn');
						}
					}),
					createElement('span', null, 'Notificación Push CoDi (recibe el cobro en tu celular)')
				)
			),
			mode === 'pn'
				? createElement(
					'div',
					{ className: 'wc-codi-phone-wrap' },
					createElement(
						'label',
						{ htmlFor: 'wc-codi-blocks-phone' },
						'Número celular (10 dígitos en México) *'
					),
					createElement('input', {
						id: 'wc-codi-blocks-phone',
						type: 'tel',
						className: 'wc-codi-phone-input',
						maxLength: 10,
						inputMode: 'numeric',
						autoComplete: 'tel-national',
						placeholder: '5512345678',
						value: phone,
						onChange: function (event) {
							var sanitized = String(event.target.value || '').replace(/\D+/g, '').slice(0, 10);
							setPhone(sanitized);
						}
					})
				)
				: null
		);
	}

	registerPaymentMethod({
		name: 'codi_pey',
		label: createElement(Label, null),
		content: createElement(CodiContent, null),
		edit: createElement(CodiContent, null),
		canMakePayment: function () {
			return true;
		},
		ariaLabel: labelText,
		supports: {
			features: Array.isArray(settings.supports) ? settings.supports : ['products']
		}
	});
})();
