<?php
/**
 * Plugin Name: WooCommerce CoDi Gateway (Pey)
 * Plugin URI: https://github.com/hector-esquer/bounty-wc-codi-gateway
 * Description: Pasarela de pagos CoDi (Código QR y Notificación Push) para WooCommerce mediante gateway serverless en AWS y API de Pey. Integración independiente no afiliada oficialmente a Pey ni a Banco de México.
 * Version: 1.0.1
 * Author: Héctor Esquer
 * License: GPL-2.0-or-later
 * License URI: https://www.gnu.org/licenses/gpl-2.0.html
 * Text Domain: wc-codi-pey-gateway
 * Requires at least: 6.4
 * Tested up to: 6.7
 * Requires PHP: 8.1
 * WC requires at least: 8.0
 * WC tested up to: 9.5
 *
 * @package WC_Codi_Pey_Gateway
 */

if ( ! defined( 'ABSPATH' ) ) {
	exit;
}

define( 'WC_CODI_GW_VERSION', '1.0.1' );
define( 'WC_CODI_GW_PLUGIN_FILE', __FILE__ );
define( 'WC_CODI_GW_PLUGIN_DIR', plugin_dir_path( __FILE__ ) );
define( 'WC_CODI_GW_PLUGIN_URL', plugin_dir_url( __FILE__ ) );
define( 'WC_CODI_GW_GATEWAY_ID', 'codi_pey' );

/**
 * Declare compatibility with WooCommerce HPOS (custom order tables) and Cart/Checkout Blocks.
 */
add_action(
	'before_woocommerce_init',
	function () {
		if ( class_exists( \Automattic\WooCommerce\Utilities\FeaturesUtil::class ) ) {
			\Automattic\WooCommerce\Utilities\FeaturesUtil::declare_compatibility( 'custom_order_tables', __FILE__, true );
			\Automattic\WooCommerce\Utilities\FeaturesUtil::declare_compatibility( 'cart_checkout_blocks', __FILE__, true );
		}
	}
);

/**
 * Display admin notice when WooCommerce is inactive.
 *
 * @return void
 */
function wc_codi_gw_missing_woocommerce_notice() {
	if ( ! current_user_can( 'activate_plugins' ) ) {
		return;
	}
	printf(
		'<div class="notice notice-error"><p>%s</p></div>',
		esc_html__( 'WooCommerce CoDi Gateway (Pey) requiere que WooCommerce esté instalado y activo.', 'wc-codi-pey-gateway' )
	);
}

/**
 * Initialize gateway classes and REST endpoints once plugins are loaded.
 *
 * @return void
 */
function wc_codi_gw_init() {
	if ( ! class_exists( 'WooCommerce' ) || ! class_exists( 'WC_Payment_Gateway' ) ) {
		add_action( 'admin_notices', 'wc_codi_gw_missing_woocommerce_notice' );
		return;
	}

	require_once WC_CODI_GW_PLUGIN_DIR . 'includes/class-wc-codi-rest.php';
	require_once WC_CODI_GW_PLUGIN_DIR . 'includes/class-wc-codi-gateway.php';

	WC_Codi_Pey_REST::register_hooks();
	WC_Codi_Pey_Gateway::register_static_hooks();

	add_filter( 'woocommerce_payment_gateways', 'wc_codi_gw_register_gateway' );
	add_filter( 'plugin_action_links_' . plugin_basename( __FILE__ ), 'wc_codi_gw_plugin_action_links' );
}
add_action( 'plugins_loaded', 'wc_codi_gw_init', 20 );

/**
 * Add the CoDi gateway class to WooCommerce payment gateways.
 *
 * @param array $gateways Existing gateway classes.
 * @return array
 */
function wc_codi_gw_register_gateway( $gateways ) {
	$gateways[] = 'WC_Codi_Pey_Gateway';
	return $gateways;
}

/**
 * Add direct Settings link on the WordPress Plugins page.
 *
 * @param array $links Existing action links.
 * @return array
 */
function wc_codi_gw_plugin_action_links( $links ) {
	$settings_url  = admin_url( 'admin.php?page=wc-settings&tab=checkout&section=' . WC_CODI_GW_GATEWAY_ID );
	$settings_link = sprintf(
		'<a href="%s">%s</a>',
		esc_url( $settings_url ),
		esc_html__( 'Ajustes', 'wc-codi-pey-gateway' )
	);
	array_unshift( $links, $settings_link );
	return $links;
}

/**
 * Register WooCommerce Checkout Block integration.
 *
 * @return void
 */
function wc_codi_gw_register_blocks() {
	if ( ! class_exists( \Automattic\WooCommerce\Blocks\Payments\Integrations\AbstractPaymentMethodType::class ) ) {
		return;
	}

	require_once WC_CODI_GW_PLUGIN_DIR . 'includes/class-wc-codi-blocks.php';

	add_action(
		'woocommerce_blocks_payment_method_type_registration',
		function ( \Automattic\WooCommerce\Blocks\Payments\PaymentMethodRegistry $payment_method_registry ) {
			$payment_method_registry->register( new WC_Codi_Pey_Blocks_Support() );
		}
	);
}

if ( did_action( 'woocommerce_blocks_loaded' ) ) {
	wc_codi_gw_register_blocks();
} else {
	add_action( 'woocommerce_blocks_loaded', 'wc_codi_gw_register_blocks' );
}
