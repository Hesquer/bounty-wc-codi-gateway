<?php
/**
 * WooCommerce Checkout Block integration for CoDi Payment Gateway.
 *
 * @package WC_Codi_Pey_Gateway
 */

if ( ! defined( 'ABSPATH' ) ) {
	exit;
}

use Automattic\WooCommerce\Blocks\Payments\Integrations\AbstractPaymentMethodType;

/**
 * Registers the CoDi payment method for WooCommerce Cart & Checkout Blocks.
 */
final class WC_Codi_Pey_Blocks_Support extends AbstractPaymentMethodType {

	/**
	 * Payment method identifier (must match WC_Codi_Pey_Gateway::$id).
	 *
	 * @var string
	 */
	protected $name = WC_CODI_GW_GATEWAY_ID;

	/**
	 * Initialize payment method settings from WooCommerce options.
	 *
	 * @return void
	 */
	public function initialize() {
		$this->settings = get_option( 'woocommerce_' . WC_CODI_GW_GATEWAY_ID . '_settings', array() );
		if ( ! is_array( $this->settings ) ) {
			$this->settings = array();
		}
	}

	/**
	 * Determine whether the payment method is active for Checkout Block rendering.
	 *
	 * @return bool
	 */
	public function is_active() {
		if ( 'yes' !== (string) $this->get_setting( 'enabled', 'no' ) ) {
			return false;
		}
		if ( function_exists( 'get_woocommerce_currency' ) && 'MXN' !== get_woocommerce_currency() ) {
			return false;
		}
		$api_url    = trim( (string) $this->get_setting( 'api_base_url', '' ) );
		$gw_token   = trim( (string) $this->get_setting( 'gateway_api_token', '' ) );
		$cb_secret  = trim( (string) $this->get_setting( 'callback_hmac_secret', '' ) );
		return ( '' !== $api_url && '' !== $gw_token && '' !== $cb_secret );
	}

	/**
	 * Register and return script handles for the Checkout Block.
	 *
	 * @return string[]
	 */
	public function get_payment_method_script_handles() {
		wp_enqueue_style(
			'wc-codi-pey-gateway',
			WC_CODI_GW_PLUGIN_URL . 'assets/css/codi-gateway.css',
			array(),
			WC_CODI_GW_VERSION
		);

		wp_register_script(
			'wc-codi-pey-blocks',
			WC_CODI_GW_PLUGIN_URL . 'assets/js/codi-blocks.js',
			array(
				'wc-blocks-registry',
				'wc-settings',
				'wp-element',
				'wp-html-entities',
				'wp-i18n',
			),
			WC_CODI_GW_VERSION,
			true
		);

		return array( 'wc-codi-pey-blocks' );
	}

	/**
	 * Expose non-sensitive configuration data to codi-blocks.js via wcSettings.
	 *
	 * @return array
	 */
	public function get_payment_method_data() {
		$default_mode = (string) $this->get_setting( 'default_mode', 'qr' );
		if ( ! in_array( $default_mode, array( 'qr', 'pn' ), true ) ) {
			$default_mode = 'qr';
		}

		return array(
			'title'       => (string) $this->get_setting( 'title', __( 'Pago con CoDi (QR o Notificación Push)', 'wc-codi-pey-gateway' ) ),
			'description' => (string) $this->get_setting( 'description', __( 'Paga al instante desde la app de tu banco en México con código QR CoDi o notificación push a tu celular.', 'wc-codi-pey-gateway' ) ),
			'defaultMode' => $default_mode,
			'supports'    => array( 'products' ),
		);
	}
}
