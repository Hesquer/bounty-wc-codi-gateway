<?php
/**
 * WooCommerce CoDi Payment Gateway (QR & Push Notification).
 *
 * @package WC_Codi_Pey_Gateway
 */

if ( ! defined( 'ABSPATH' ) ) {
	exit;
}

/**
 * Payment gateway integrating WooCommerce with the AWS serverless CoDi backend.
 */
class WC_Codi_Pey_Gateway extends WC_Payment_Gateway {

	/**
	 * Guard against duplicate static hook registration across multiple gateway instantiations.
	 *
	 * @var bool
	 */
	private static bool $static_hooks_registered = false;

	/**
	 * Base URL of the AWS CDK API Gateway HTTP API (no trailing slash).
	 *
	 * @var string
	 */
	protected string $api_base_url = '';

	/**
	 * Shared X-Gateway-Token secret used to authenticate WordPress -> AWS calls.
	 *
	 * @var string
	 */
	protected string $gateway_api_token = '';

	/**
	 * Shared HMAC-SHA256 secret used to verify AWS -> WordPress callbacks.
	 *
	 * @var string
	 */
	protected string $callback_hmac_secret = '';

	/**
	 * Default CoDi flow ('qr' or 'pn').
	 *
	 * @var string
	 */
	protected string $default_mode = 'qr';

	/**
	 * Charge expiration in seconds (>= 360).
	 *
	 * @var int
	 */
	protected int $expiration_seconds = 600;

	/**
	 * Prefix prepended to the order number in the CoDi payment concept.
	 *
	 * @var string
	 */
	protected string $concept_prefix = 'Pedido';

	/**
	 * Whether debug logging to WC_Logger is enabled.
	 *
	 * @var bool
	 */
	protected bool $debug_logging = false;

	/**
	 * Constructor.
	 */
	public function __construct() {
		$this->id                 = WC_CODI_GW_GATEWAY_ID;
		$this->has_fields         = true;
		$this->method_title       = __( 'CoDi (QR y Notificación Push)', 'wc-codi-pey-gateway' );
		$this->method_description = __( 'Acepta pagos CoDi en México mediante código QR o Notificación Push a través de tu backend AWS y la API de Pey. Integración independiente no afiliada oficialmente a Pey ni a Banco de México.', 'wc-codi-pey-gateway' );
		$this->supports           = array( 'products' );

		$this->init_form_fields();
		$this->init_settings();

		$this->enabled              = (string) $this->get_option( 'enabled', 'no' );
		$this->title                = (string) $this->get_option( 'title', __( 'Pago con CoDi (QR o Notificación Push)', 'wc-codi-pey-gateway' ) );
		$this->description          = (string) $this->get_option( 'description', __( 'Paga al instante desde la app de tu banco en México con código QR CoDi o notificación push a tu celular.', 'wc-codi-pey-gateway' ) );
		$this->api_base_url         = untrailingslashit( trim( (string) $this->get_option( 'api_base_url', '' ) ) );
		$this->gateway_api_token    = trim( (string) $this->get_option( 'gateway_api_token', '' ) );
		$this->callback_hmac_secret = trim( (string) $this->get_option( 'callback_hmac_secret', '' ) );
		$default_mode               = (string) $this->get_option( 'default_mode', 'qr' );
		$this->default_mode         = in_array( $default_mode, array( 'qr', 'pn' ), true ) ? $default_mode : 'qr';
		$this->expiration_seconds   = max( 360, absint( $this->get_option( 'expiration_seconds', 600 ) ) );
		$this->concept_prefix       = (string) $this->get_option( 'concept_prefix', 'Pedido' );
		$this->debug_logging        = ( 'yes' === $this->get_option( 'debug_logging', 'no' ) );

		add_action( 'woocommerce_update_options_payment_gateways_' . $this->id, array( $this, 'process_admin_options' ) );
	}

	/**
	 * Register display and asset hooks exactly once per request.
	 *
	 * @return void
	 */
	public static function register_static_hooks() {
		if ( self::$static_hooks_registered ) {
			return;
		}
		self::$static_hooks_registered = true;

		add_action( 'wp_enqueue_scripts', array( __CLASS__, 'enqueue_frontend_assets' ) );
		add_action( 'woocommerce_thankyou_' . WC_CODI_GW_GATEWAY_ID, array( __CLASS__, 'render_thankyou_panel' ), 10, 1 );
		add_action( 'woocommerce_order_details_after_order_table', array( __CLASS__, 'render_view_order_panel' ), 10, 1 );
		add_action( 'woocommerce_admin_order_data_after_billing_address', array( __CLASS__, 'render_admin_order_meta' ), 10, 1 );
	}

	/**
	 * Enqueue frontend stylesheet and polling/checkout helper script.
	 *
	 * @return void
	 */
	public static function enqueue_frontend_assets() {
		if ( ! function_exists( 'is_checkout' ) ) {
			return;
		}
		$should_load = is_checkout()
			|| is_wc_endpoint_url( 'order-received' )
			|| is_wc_endpoint_url( 'order-pay' )
			|| is_wc_endpoint_url( 'view-order' );

		if ( ! $should_load ) {
			return;
		}

		wp_enqueue_style(
			'wc-codi-pey-gateway',
			WC_CODI_GW_PLUGIN_URL . 'assets/css/codi-gateway.css',
			array(),
			WC_CODI_GW_VERSION
		);

		wp_enqueue_script(
			'wc-codi-pey-poll',
			WC_CODI_GW_PLUGIN_URL . 'assets/js/codi-checkout-poll.js',
			array(),
			WC_CODI_GW_VERSION,
			true
		);
	}

	/**
	 * Define gateway admin settings fields.
	 *
	 * Note: PEY_API_KEY and PEY_WEBHOOK_SECRET are never stored in WordPress;
	 * they stay exclusively inside AWS SSM Parameter Store.
	 *
	 * @return void
	 */
	public function init_form_fields() {
		$this->form_fields = array(
			'enabled'              => array(
				'title'   => __( 'Activar / Desactivar', 'wc-codi-pey-gateway' ),
				'type'    => 'checkbox',
				'label'   => __( 'Habilitar pagos con CoDi (QR o Notificación Push)', 'wc-codi-pey-gateway' ),
				'default' => 'no',
			),
			'title'                => array(
				'title'       => __( 'Título en checkout', 'wc-codi-pey-gateway' ),
				'type'        => 'text',
				'description' => __( 'Nombre visible para el cliente durante la compra.', 'wc-codi-pey-gateway' ),
				'default'     => __( 'Pago con CoDi (QR o Notificación Push)', 'wc-codi-pey-gateway' ),
				'desc_tip'    => true,
			),
			'description'          => array(
				'title'       => __( 'Descripción', 'wc-codi-pey-gateway' ),
				'type'        => 'textarea',
				'description' => __( 'Instrucción breve mostrada al seleccionar CoDi en el checkout.', 'wc-codi-pey-gateway' ),
				'default'     => __( 'Paga al instante desde la app de tu banco en México con código QR CoDi o notificación push a tu celular.', 'wc-codi-pey-gateway' ),
				'desc_tip'    => true,
			),
			'api_base_url'         => array(
				'title'       => __( 'URL base del Gateway AWS', 'wc-codi-pey-gateway' ),
				'type'        => 'text',
				'description' => __( 'Salida ApiBaseUrl de tu stack CDK en AWS (sin barra diagonal al final).', 'wc-codi-pey-gateway' ),
				'placeholder' => 'https://xxxxxxxxxx.execute-api.us-east-1.amazonaws.com',
				'default'     => '',
			),
			'gateway_api_token'    => array(
				'title'       => __( 'Token del Gateway (X-Gateway-Token)', 'wc-codi-pey-gateway' ),
				'type'        => 'password',
				'description' => __( 'Debe coincidir con /codi-gateway/gateway-api-token en AWS SSM. Nunca ingreses aquí tu PEY_API_KEY.', 'wc-codi-pey-gateway' ),
				'default'     => '',
			),
			'callback_hmac_secret' => array(
				'title'       => __( 'Secreto HMAC de Callback', 'wc-codi-pey-gateway' ),
				'type'        => 'password',
				'description' => __( 'Debe coincidir con /codi-gateway/callback-hmac-secret en AWS SSM. Nunca ingreses aquí tu PEY_WEBHOOK_SECRET.', 'wc-codi-pey-gateway' ),
				'default'     => '',
			),
			'default_mode'         => array(
				'title'       => __( 'Modo predeterminado', 'wc-codi-pey-gateway' ),
				'type'        => 'select',
				'description' => __( 'Opción seleccionada inicialmente en el checkout.', 'wc-codi-pey-gateway' ),
				'default'     => 'qr',
				'options'     => array(
					'qr' => __( 'Código QR CoDi', 'wc-codi-pey-gateway' ),
					'pn' => __( 'Notificación Push CoDi (celular 10 dígitos)', 'wc-codi-pey-gateway' ),
				),
			),
			'expiration_seconds'   => array(
				'title'             => __( 'Expiración del cobro (segundos)', 'wc-codi-pey-gateway' ),
				'type'              => 'number',
				'description'       => __( 'Mínimo permitido: 360 segundos (6 minutos). Predeterminado: 600 segundos (10 minutos).', 'wc-codi-pey-gateway' ),
				'default'           => '600',
				'custom_attributes' => array(
					'min'  => 360,
					'step' => 30,
				),
			),
			'concept_prefix'       => array(
				'title'       => __( 'Prefijo del concepto', 'wc-codi-pey-gateway' ),
				'type'        => 'text',
				'description' => __( 'Prefijo usado para construir el concepto bancario (recortado automáticamente a 40 caracteres).', 'wc-codi-pey-gateway' ),
				'default'     => 'Pedido',
			),
			'debug_logging'        => array(
				'title'   => __( 'Registro de depuración', 'wc-codi-pey-gateway' ),
				'type'    => 'checkbox',
				'label'   => __( 'Registrar eventos técnicos en WooCommerce > Estado > Registros (sin secretos ni payloads completos)', 'wc-codi-pey-gateway' ),
				'default' => 'no',
			),
		);
	}

	/**
	 * Render admin settings page with helpful callback/currency diagnostics.
	 *
	 * @return void
	 */
	public function admin_options() {
		$callback_url = rest_url( 'codi-gw/v1/callback' );
		$currency     = get_woocommerce_currency();

		echo '<div class="notice notice-info inline"><p>';
		printf(
			/* translators: %s: REST callback URL */
			esc_html__( 'URL de callback para el backend AWS: %s (requiere HTTPS válido en producción).', 'wc-codi-pey-gateway' ),
			'<code>' . esc_html( $callback_url ) . '</code>'
		);
		echo '<br />';
		esc_html_e( 'Seguridad: WordPress nunca almacena PEY_API_KEY ni PEY_WEBHOOK_SECRET; esas llaves permanecen únicamente en AWS SSM Parameter Store.', 'wc-codi-pey-gateway' );
		echo '</p></div>';

		if ( 'MXN' !== $currency ) {
			echo '<div class="notice notice-warning inline"><p>';
			printf(
				/* translators: %s: Active WooCommerce currency code */
				esc_html__( 'La moneda actual de WooCommerce es %s. CoDi opera exclusivamente en MXN, por lo que la pasarela permanecerá oculta hasta configurar Peso mexicano (MXN).', 'wc-codi-pey-gateway' ),
				'<strong>' . esc_html( $currency ) . '</strong>'
			);
			echo '</p></div>';
		}

		parent::admin_options();
	}

	/**
	 * Check whether the gateway is properly configured and available in checkout.
	 *
	 * @return bool
	 */
	public function is_available() {
		if ( ! parent::is_available() ) {
			return false;
		}
		if ( 'MXN' !== get_woocommerce_currency() ) {
			return false;
		}
		if ( '' === $this->api_base_url || '' === $this->gateway_api_token || '' === $this->callback_hmac_secret ) {
			return false;
		}
		return true;
	}

	/**
	 * Render payment mode selector and phone input on Classic Checkout.
	 *
	 * @return void
	 */
	public function payment_fields() {
		if ( '' !== $this->description ) {
			echo '<p class="wc-codi-description">' . wp_kses_post( wpautop( $this->description ) ) . '</p>';
		}

		$selected_mode = $this->default_mode;
		$posted_mode   = self::get_posted_mode( $this->default_mode );
		if ( in_array( $posted_mode, array( 'qr', 'pn' ), true ) ) {
			$selected_mode = $posted_mode;
		}
		$posted_phone = self::get_posted_phone();
		?>
		<fieldset id="wc-codi-classic-fields" class="wc-codi-classic-fields">
			<legend class="screen-reader-text"><?php esc_html_e( 'Método CoDi', 'wc-codi-pey-gateway' ); ?></legend>
			<div class="wc-codi-mode-group">
				<label class="wc-codi-mode-option">
					<input
						type="radio"
						class="wc-codi-mode-radio"
						name="codi_mode"
						value="qr"
						<?php checked( $selected_mode, 'qr' ); ?>
					/>
					<span><?php esc_html_e( 'Código QR CoDi (escanea desde la app de tu banco)', 'wc-codi-pey-gateway' ); ?></span>
				</label>
				<label class="wc-codi-mode-option">
					<input
						type="radio"
						class="wc-codi-mode-radio"
						name="codi_mode"
						value="pn"
						<?php checked( $selected_mode, 'pn' ); ?>
					/>
					<span><?php esc_html_e( 'Notificación Push CoDi (recibe el cobro en tu celular)', 'wc-codi-pey-gateway' ); ?></span>
				</label>
			</div>
			<div class="wc-codi-phone-wrap" id="wc-codi-phone-wrap" style="<?php echo esc_attr( 'pn' === $selected_mode ? '' : 'display:none;' ); ?>">
				<label for="codi_phone">
					<?php esc_html_e( 'Número celular (10 dígitos en México)', 'wc-codi-pey-gateway' ); ?>
					<span class="required">*</span>
				</label>
				<input
					type="tel"
					id="codi_phone"
					name="codi_phone"
					class="input-text wc-codi-phone-input"
					maxlength="10"
					inputmode="numeric"
					autocomplete="tel-national"
					placeholder="5512345678"
					value="<?php echo esc_attr( $posted_phone ); ?>"
				/>
			</div>
		</fieldset>
		<?php
	}

	/**
	 * Validate Classic Checkout fields before process_payment().
	 *
	 * WooCommerce verifies the checkout nonce prior to calling validate_fields().
	 *
	 * @return bool
	 */
	public function validate_fields() {
		$mode = self::get_posted_mode( $this->default_mode );
		if ( ! in_array( $mode, array( 'qr', 'pn' ), true ) ) {
			wc_add_notice( __( 'Selecciona un método CoDi válido (QR o Notificación Push).', 'wc-codi-pey-gateway' ), 'error' );
			return false;
		}

		if ( 'pn' === $mode ) {
			$phone = self::get_posted_phone();
			if ( ! preg_match( '/^[0-9]{10}$/', $phone ) ) {
				wc_add_notice( __( 'Ingresa un número celular válido de 10 dígitos para recibir la notificación push CoDi.', 'wc-codi-pey-gateway' ), 'error' );
				return false;
			}
		}

		return true;
	}

	/**
	 * Create a CoDi charge via AWS backend and redirect to Order Received polling view.
	 *
	 * WooCommerce Classic Checkout and Store API LegacyPaymentHandler verify nonces
	 * before invoking process_payment().
	 *
	 * @param int $order_id Order ID.
	 * @return array
	 */
	public function process_payment( $order_id ) {
		$order = wc_get_order( absint( $order_id ) );
		if ( ! $order instanceof WC_Order ) {
			wc_add_notice( __( 'No encontramos el pedido para procesar el pago CoDi.', 'wc-codi-pey-gateway' ), 'error' );
			return array( 'result' => 'failure' );
		}

		if ( '' === $this->api_base_url || '' === $this->gateway_api_token ) {
			wc_add_notice( __( 'La pasarela CoDi no está configurada correctamente. Contacta al comercio.', 'wc-codi-pey-gateway' ), 'error' );
			return array( 'result' => 'failure' );
		}

		$mode  = self::get_posted_mode( $this->default_mode );
		$phone = self::get_posted_phone();

		if ( ! in_array( $mode, array( 'qr', 'pn' ), true ) ) {
			wc_add_notice( __( 'Selecciona un método CoDi válido (QR o Notificación Push).', 'wc-codi-pey-gateway' ), 'error' );
			return array( 'result' => 'failure' );
		}

		if ( 'pn' === $mode && ! preg_match( '/^[0-9]{10}$/', $phone ) ) {
			wc_add_notice( __( 'Ingresa un número celular válido de 10 dígitos para recibir la notificación push CoDi.', 'wc-codi-pey-gateway' ), 'error' );
			return array( 'result' => 'failure' );
		}

		$amount = (float) wc_format_decimal( $order->get_total(), 2 );
		if ( $amount <= 0 || $amount > 1000000 ) {
			wc_add_notice( __( 'El monto del pedido está fuera del rango permitido por CoDi.', 'wc-codi-pey-gateway' ), 'error' );
			return array( 'result' => 'failure' );
		}

		$concept      = self::build_concept( $this->concept_prefix, (string) $order->get_order_number() );
		$callback_url = rest_url( 'codi-gw/v1/callback' );

		$request_payload = array(
			'orderId'     => (string) $order->get_id(),
			'mode'        => $mode,
			'amount'      => $amount,
			'concept'     => $concept,
			'expiration'  => max( 360, absint( $this->expiration_seconds ) ),
			'callbackUrl' => $callback_url,
			'siteUrl'     => home_url(),
			'metadata'    => array(
				'siteUrl'     => home_url(),
				'orderNumber' => (string) $order->get_order_number(),
			),
		);

		if ( 'pn' === $mode ) {
			$request_payload['phoneNumber'] = $phone;
		}

		$response = wp_remote_post(
			$this->api_base_url . '/charges',
			array(
				'timeout' => 15,
				'headers' => array(
					'Content-Type'    => 'application/json',
					'Accept'          => 'application/json',
					'X-Gateway-Token' => $this->gateway_api_token,
				),
				'body'    => wp_json_encode( $request_payload ),
			)
		);

		if ( is_wp_error( $response ) ) {
			$this->log_debug( 'Charge creation transport error: ' . $response->get_error_message() );
			wc_add_notice( __( 'No pudimos conectar con el servicio CoDi. Intenta de nuevo en unos momentos.', 'wc-codi-pey-gateway' ), 'error' );
			return array( 'result' => 'failure' );
		}

		$http_code = wp_remote_retrieve_response_code( $response );
		$raw_body  = wp_remote_retrieve_body( $response );
		$data      = json_decode( $raw_body, true );

		if ( $http_code < 200 || $http_code >= 300 || ! is_array( $data ) || empty( $data['chargeId'] ) ) {
			$error_detail = is_array( $data ) && ! empty( $data['error'] ) ? sanitize_text_field( (string) $data['error'] ) : 'HTTP ' . $http_code;
			$this->log_debug( sprintf( 'Charge creation failed for order %d: %s', $order->get_id(), $error_detail ) );
			wc_add_notice( __( 'No fue posible generar el cobro CoDi. Por favor intenta de nuevo.', 'wc-codi-pey-gateway' ), 'error' );
			return array( 'result' => 'failure' );
		}

		$charge_id  = sanitize_text_field( (string) $data['chargeId'] );
		$num_ref    = sanitize_text_field( (string) ( $data['numRef'] ?? '' ) );
		$expires_at = absint( $data['expiresAt'] ?? 0 );
		$codi_id    = sanitize_text_field( (string) ( $data['codiId'] ?? ( $data['codiQrId'] ?? '' ) ) );

		$order->update_meta_data( '_codi_charge_id', $charge_id );
		$order->update_meta_data( '_codi_mode', $mode );
		$order->update_meta_data( '_codi_num_ref', $num_ref );
		$order->update_meta_data( '_codi_expires_at', $expires_at );
		$order->update_meta_data( '_codi_id', $codi_id );

		if ( 'qr' === $mode ) {
			$qr_uri    = self::normalize_qr_image_data_uri( (string) ( $data['qrImage'] ?? '' ) );
			$qr_string = sanitize_text_field( (string) ( $data['qrString'] ?? '' ) );
			$order->update_meta_data( '_codi_qr_image', $qr_uri );
			$order->update_meta_data( '_codi_qr_string', $qr_string );
			$order->update_meta_data( '_codi_phone_masked', '' );
		} else {
			$order->update_meta_data( '_codi_qr_image', '' );
			$order->update_meta_data( '_codi_qr_string', '' );
			$order->update_meta_data( '_codi_phone_masked', self::mask_phone( $phone ) );
		}

		if ( '' === (string) $order->get_meta( '_codi_needs_review', true ) ) {
			$order->update_meta_data( '_codi_needs_review', '0' );
			$order->update_meta_data( '_codi_review_reason', '' );
		}

		$note = sprintf(
			/* translators: 1: mode (QR/PN), 2: chargeId, 3: numRef */
			__( 'Cobro CoDi generado (%1$s). Charge ID: %2$s | Referencia: %3$s', 'wc-codi-pey-gateway' ),
			strtoupper( $mode ),
			$charge_id,
			$num_ref
		);

		if ( $order->has_status( 'failed' ) ) {
			$order->save();
			$order->update_status( 'pending', $note );
		} else {
			$order->add_order_note( $note );
			$order->save();
		}

		if ( function_exists( 'WC' ) && WC()->cart ) {
			WC()->cart->empty_cart();
		}

		return array(
			'result'   => 'success',
			'redirect' => $this->get_return_url( $order ),
		);
	}

	/**
	 * Normalize a QR image returned by the AWS backend into a safe data URI.
	 *
	 * Live Pey responses return raw base64 PNG without the data:image/png;base64, prefix.
	 *
	 * @param string $qr_image Raw base64 or data URI string.
	 * @return string Safe data:image/... URI or empty string when invalid.
	 */
	public static function normalize_qr_image_data_uri( string $qr_image ): string {
		$qr = trim( $qr_image );
		if ( '' === $qr ) {
			return '';
		}

		if ( 0 === strpos( $qr, 'data:image/' ) ) {
			if ( preg_match( '#^data:image/(png|jpeg|jpg|gif|webp);base64,[A-Za-z0-9+/=\s]+$#i', $qr ) ) {
				$normalized = preg_replace( '/\s+/', '', $qr );
				return is_string( $normalized ) ? $normalized : '';
			}
			return '';
		}

		$clean_base64 = preg_replace( '/\s+/', '', $qr );
		if ( ! is_string( $clean_base64 ) || '' === $clean_base64 ) {
			return '';
		}
		if ( ! preg_match( '/^[A-Za-z0-9+\/=]+$/', $clean_base64 ) ) {
			return '';
		}

		return 'data:image/png;base64,' . $clean_base64;
	}

	/**
	 * Render the CoDi payment panel on the WooCommerce Thank You page.
	 *
	 * @param int $order_id Order ID.
	 * @return void
	 */
	public static function render_thankyou_panel( $order_id ) {
		$order = wc_get_order( absint( $order_id ) );
		if ( ! $order instanceof WC_Order || WC_CODI_GW_GATEWAY_ID !== $order->get_payment_method() ) {
			return;
		}
		self::output_order_panel( $order );
	}

	/**
	 * Render the CoDi payment panel on View Order when outside the Thank You endpoint.
	 *
	 * @param WC_Order $order Order instance.
	 * @return void
	 */
	public static function render_view_order_panel( $order ) {
		if ( ! $order instanceof WC_Order || WC_CODI_GW_GATEWAY_ID !== $order->get_payment_method() ) {
			return;
		}
		if ( function_exists( 'is_wc_endpoint_url' ) && is_wc_endpoint_url( 'order-received' ) ) {
			return;
		}
		self::output_order_panel( $order );
	}

	/**
	 * Output the CoDi payment instructions, QR code, and live polling container.
	 *
	 * @param WC_Order $order WooCommerce order.
	 * @return void
	 */
	protected static function output_order_panel( WC_Order $order ) {
		wp_enqueue_style(
			'wc-codi-pey-gateway',
			WC_CODI_GW_PLUGIN_URL . 'assets/css/codi-gateway.css',
			array(),
			WC_CODI_GW_VERSION
		);
		wp_enqueue_script(
			'wc-codi-pey-poll',
			WC_CODI_GW_PLUGIN_URL . 'assets/js/codi-checkout-poll.js',
			array(),
			WC_CODI_GW_VERSION,
			true
		);

		$order_status  = $order->get_status();
		$mode          = (string) $order->get_meta( '_codi_mode', true );
		$num_ref       = (string) $order->get_meta( '_codi_num_ref', true );
		$expires_at    = absint( $order->get_meta( '_codi_expires_at', true ) );
		$qr_image      = self::normalize_qr_image_data_uri( (string) $order->get_meta( '_codi_qr_image', true ) );
		$phone_masked  = (string) $order->get_meta( '_codi_phone_masked', true );
		$tx_id         = (string) $order->get_meta( '_codi_transaction_id', true );
		$needs_review  = ( '1' === (string) $order->get_meta( '_codi_needs_review', true ) );
		$review_reason = (string) $order->get_meta( '_codi_review_reason', true );
		$poll_url      = add_query_arg(
			'key',
			$order->get_order_key(),
			rest_url( 'codi-gw/v1/order-status/' . $order->get_id() )
		);
		$retry_url     = $order->get_checkout_payment_url();

		$badge_class = 'wc-codi-badge--pending';
		$badge_label = __( 'Esperando pago CoDi', 'wc-codi-pey-gateway' );

		if ( $order->has_status( array( 'processing', 'completed' ) ) ) {
			$badge_class = 'wc-codi-badge--paid';
			$badge_label = __( 'Pago CoDi confirmado', 'wc-codi-pey-gateway' );
		} elseif ( $needs_review || $order->has_status( 'on-hold' ) ) {
			$badge_class = 'wc-codi-badge--review';
			$badge_label = __( 'Pago en revisión manual', 'wc-codi-pey-gateway' );
		} elseif ( $order->has_status( array( 'cancelled', 'failed' ) ) ) {
			$badge_class = 'wc-codi-badge--expired';
			$badge_label = __( 'Cobro no completado', 'wc-codi-pey-gateway' );
		}
		?>
		<section
			id="wc-codi-status-box"
			class="wc-codi-panel"
			data-order-id="<?php echo esc_attr( (string) $order->get_id() ); ?>"
			data-order-status="<?php echo esc_attr( $order_status ); ?>"
			data-mode="<?php echo esc_attr( $mode ); ?>"
			data-expires-at="<?php echo esc_attr( (string) $expires_at ); ?>"
			data-poll-url="<?php echo esc_url( $poll_url ); ?>"
			data-retry-url="<?php echo esc_url( $retry_url ); ?>"
			data-poll-interval="3000"
		>
			<div class="wc-codi-panel-header">
				<h2 class="wc-codi-panel-title"><?php esc_html_e( 'Pago con CoDi', 'wc-codi-pey-gateway' ); ?></h2>
				<span id="wc-codi-status-badge" class="wc-codi-badge <?php echo esc_attr( $badge_class ); ?>">
					<?php echo esc_html( $badge_label ); ?>
				</span>
			</div>

			<div class="wc-codi-meta-grid">
				<div class="wc-codi-meta-item">
					<span class="wc-codi-meta-label"><?php esc_html_e( 'Monto exacto', 'wc-codi-pey-gateway' ); ?></span>
					<strong class="wc-codi-meta-value"><?php echo wp_kses_post( $order->get_formatted_order_total() ); ?></strong>
				</div>
				<?php if ( '' !== $num_ref ) : ?>
					<div class="wc-codi-meta-item">
						<span class="wc-codi-meta-label"><?php esc_html_e( 'Referencia numérica', 'wc-codi-pey-gateway' ); ?></span>
						<strong id="wc-codi-num-ref" class="wc-codi-meta-value"><?php echo esc_html( $num_ref ); ?></strong>
					</div>
				<?php endif; ?>
				<?php if ( 'pending' === $order_status && $expires_at > 0 ) : ?>
					<div class="wc-codi-meta-item" id="wc-codi-countdown-wrap">
						<span class="wc-codi-meta-label"><?php esc_html_e( 'Tiempo restante', 'wc-codi-pey-gateway' ); ?></span>
						<strong id="wc-codi-countdown" class="wc-codi-meta-value">--:--</strong>
					</div>
				<?php endif; ?>
				<?php if ( '' !== $tx_id ) : ?>
					<div class="wc-codi-meta-item">
						<span class="wc-codi-meta-label"><?php esc_html_e( 'Transacción CoDi', 'wc-codi-pey-gateway' ); ?></span>
						<strong id="wc-codi-tx-id" class="wc-codi-meta-value"><?php echo esc_html( $tx_id ); ?></strong>
					</div>
				<?php endif; ?>
			</div>

			<?php if ( 'pending' === $order_status ) : ?>
				<div id="wc-codi-pending-instructions" class="wc-codi-pending-instructions">
					<?php if ( 'qr' === $mode && '' !== $qr_image ) : ?>
						<div class="wc-codi-qr-wrap">
							<img
								class="wc-codi-qr-img"
								src="<?php echo esc_attr( $qr_image ); ?>"
								alt="<?php esc_attr_e( 'Código QR CoDi para pagar tu pedido', 'wc-codi-pey-gateway' ); ?>"
							/>
						</div>
						<ol class="wc-codi-steps">
							<li><?php esc_html_e( 'Abre la aplicación de tu banco en México y entra a la sección CoDi.', 'wc-codi-pey-gateway' ); ?></li>
							<li><?php esc_html_e( 'Selecciona "Pagar" o "Escanear código QR" y apunta la cámara al QR.', 'wc-codi-pey-gateway' ); ?></li>
							<li><?php esc_html_e( 'Autoriza la transferencia; esta pantalla se actualizará automáticamente al confirmarse.', 'wc-codi-pey-gateway' ); ?></li>
						</ol>
					<?php elseif ( 'pn' === $mode ) : ?>
						<div class="wc-codi-pn-box">
							<p>
								<?php
								printf(
									/* translators: %s: Masked phone number */
									esc_html__( 'Enviamos una notificación de cobro CoDi a tu celular (%s).', 'wc-codi-pey-gateway' ),
									'<strong>' . esc_html( '' !== $phone_masked ? $phone_masked : '**********' ) . '</strong>'
								);
								?>
							</p>
							<p><?php esc_html_e( 'Abre la notificación o entra a tu app bancaria en la sección CoDi para aceptar el pago. Esta pantalla se actualizará automáticamente.', 'wc-codi-pey-gateway' ); ?></p>
						</div>
					<?php endif; ?>
				</div>
			<?php endif; ?>

			<?php if ( $needs_review ) : ?>
				<div class="wc-codi-alert wc-codi-alert--review">
					<?php
					printf(
						/* translators: %s: Review reason code */
						esc_html__( 'Se detectó una incidencia en el pago (%s). Nuestro equipo la revisará a la brevedad.', 'wc-codi-pey-gateway' ),
						esc_html( '' !== $review_reason ? $review_reason : 'REVIEW_REQUIRED' )
					);
					?>
				</div>
			<?php endif; ?>

			<div id="wc-codi-live-message" class="wc-codi-live-message" aria-live="polite"></div>

			<div id="wc-codi-retry-wrap" class="wc-codi-retry-wrap" style="display:none;">
				<p><?php esc_html_e( 'El tiempo del código CoDi expiró. Puedes generar un nuevo cobro para completar tu pedido.', 'wc-codi-pey-gateway' ); ?></p>
				<a class="button wc-codi-btn-retry" href="<?php echo esc_url( $retry_url ); ?>">
					<?php esc_html_e( 'Generar nuevo cobro CoDi', 'wc-codi-pey-gateway' ); ?>
				</a>
			</div>
		</section>
		<?php
	}

	/**
	 * Display CoDi charge metadata inside the WooCommerce Admin Order view (HPOS-safe).
	 *
	 * @param WC_Order $order WooCommerce order.
	 * @return void
	 */
	public static function render_admin_order_meta( $order ) {
		if ( ! $order instanceof WC_Order || WC_CODI_GW_GATEWAY_ID !== $order->get_payment_method() ) {
			return;
		}

		$charge_id     = (string) $order->get_meta( '_codi_charge_id', true );
		$mode          = (string) $order->get_meta( '_codi_mode', true );
		$num_ref       = (string) $order->get_meta( '_codi_num_ref', true );
		$codi_id       = (string) $order->get_meta( '_codi_id', true );
		$tx_id         = (string) $order->get_meta( '_codi_transaction_id', true );
		$phone_masked  = (string) $order->get_meta( '_codi_phone_masked', true );
		$needs_review  = ( '1' === (string) $order->get_meta( '_codi_needs_review', true ) );
		$review_reason = (string) $order->get_meta( '_codi_review_reason', true );

		if ( '' === $charge_id && '' === $tx_id ) {
			return;
		}
		?>
		<div class="wc-codi-admin-meta" style="margin-top:12px;padding:10px;border:1px solid #dcdcde;background:#fff;">
			<h4 style="margin:0 0 6px;"><?php esc_html_e( 'Detalles CoDi (Pey)', 'wc-codi-pey-gateway' ); ?></h4>
			<?php if ( $needs_review ) : ?>
				<p style="color:#b32d2e;font-weight:600;margin:0 0 6px;">
					<?php
					printf(
						/* translators: %s: Review reason */
						esc_html__( 'Revisión manual requerida: %s', 'wc-codi-pey-gateway' ),
						esc_html( $review_reason )
					);
					?>
				</p>
			<?php endif; ?>
			<p style="margin:0;">
				<?php if ( '' !== $charge_id ) : ?>
					<strong><?php esc_html_e( 'Charge ID:', 'wc-codi-pey-gateway' ); ?></strong> <?php echo esc_html( $charge_id ); ?><br />
				<?php endif; ?>
				<?php if ( '' !== $mode ) : ?>
					<strong><?php esc_html_e( 'Modo:', 'wc-codi-pey-gateway' ); ?></strong> <?php echo esc_html( strtoupper( $mode ) ); ?><br />
				<?php endif; ?>
				<?php if ( '' !== $num_ref ) : ?>
					<strong><?php esc_html_e( 'Referencia:', 'wc-codi-pey-gateway' ); ?></strong> <?php echo esc_html( $num_ref ); ?><br />
				<?php endif; ?>
				<?php if ( '' !== $codi_id ) : ?>
					<strong><?php esc_html_e( 'CoDi ID:', 'wc-codi-pey-gateway' ); ?></strong> <?php echo esc_html( $codi_id ); ?><br />
				<?php endif; ?>
				<?php if ( '' !== $phone_masked ) : ?>
					<strong><?php esc_html_e( 'Teléfono:', 'wc-codi-pey-gateway' ); ?></strong> <?php echo esc_html( $phone_masked ); ?><br />
				<?php endif; ?>
				<?php if ( '' !== $tx_id ) : ?>
					<strong><?php esc_html_e( 'Transacción:', 'wc-codi-pey-gateway' ); ?></strong> <?php echo esc_html( $tx_id ); ?>
				<?php endif; ?>
			</p>
		</div>
		<?php
	}

	/**
	 * Read and sanitize the selected CoDi mode from checkout POST data.
	 *
	 * @param string $fallback Default mode when omitted.
	 * @return string
	 */
	protected static function get_posted_mode( string $fallback = 'qr' ): string {
		// phpcs:ignore WordPress.Security.NonceVerification.Missing -- Nonce verified by WooCommerce checkout / Store API.
		if ( ! isset( $_POST['codi_mode'] ) ) {
			return $fallback;
		}
		// phpcs:ignore WordPress.Security.NonceVerification.Missing -- Nonce verified by WooCommerce checkout / Store API.
		return strtolower( sanitize_text_field( wp_unslash( $_POST['codi_mode'] ) ) );
	}

	/**
	 * Read and sanitize a 10-digit Mexican mobile phone number from checkout POST data.
	 *
	 * @return string
	 */
	protected static function get_posted_phone(): string {
		// phpcs:ignore WordPress.Security.NonceVerification.Missing -- Nonce verified by WooCommerce checkout / Store API.
		if ( ! isset( $_POST['codi_phone'] ) ) {
			return '';
		}
		// phpcs:ignore WordPress.Security.NonceVerification.Missing -- Nonce verified by WooCommerce checkout / Store API.
		$raw    = sanitize_text_field( wp_unslash( $_POST['codi_phone'] ) );
		$digits = preg_replace( '/\D+/', '', $raw );
		return is_string( $digits ) ? $digits : '';
	}

	/**
	 * Mask a 10-digit phone number before persisting in order metadata.
	 *
	 * @param string $phone 10-digit numeric phone.
	 * @return string
	 */
	public static function mask_phone( string $phone ): string {
		$digits = preg_replace( '/\D+/', '', $phone );
		if ( ! is_string( $digits ) || strlen( $digits ) < 4 ) {
			return '';
		}
		return str_repeat( '*', max( 0, strlen( $digits ) - 4 ) ) . substr( $digits, -4 );
	}

	/**
	 * Build a <= 40 character CoDi payment concept string.
	 *
	 * @param string $prefix       Configured prefix.
	 * @param string $order_number Order number.
	 * @return string
	 */
	public static function build_concept( string $prefix, string $order_number ): string {
		$clean_prefix = trim( sanitize_text_field( $prefix ) );
		if ( '' === $clean_prefix ) {
			$clean_prefix = 'Pedido';
		}
		$raw = trim( preg_replace( '/[\r\n\t]+/', ' ', $clean_prefix . ' ' . $order_number ) ?? '' );
		if ( function_exists( 'mb_substr' ) ) {
			return trim( mb_substr( $raw, 0, 40, 'UTF-8' ) );
		}
		return trim( substr( $raw, 0, 40 ) );
	}

	/**
	 * Write a message to WooCommerce logger when debug logging is enabled.
	 *
	 * @param string $message Log line (never include secrets).
	 * @return void
	 */
	protected function log_debug( string $message ) {
		if ( ! $this->debug_logging || ! function_exists( 'wc_get_logger' ) ) {
			return;
		}
		wc_get_logger()->info( $message, array( 'source' => WC_CODI_GW_GATEWAY_ID ) );
	}
}
