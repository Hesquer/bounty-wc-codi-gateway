<?php
/**
 * WordPress REST API endpoints for signed AWS callbacks and order polling fallback.
 *
 * @package WC_Codi_Pey_Gateway
 */

if ( ! defined( 'ABSPATH' ) ) {
	exit;
}

/**
 * Handles POST /wp-json/codi-gw/v1/callback and GET /wp-json/codi-gw/v1/order-status/{order_id}.
 */
class WC_Codi_Pey_REST {

	/**
	 * REST namespace.
	 */
	const REST_NAMESPACE = 'codi-gw/v1';

	/**
	 * Timestamp replay tolerance in seconds (5 minutes).
	 */
	const MAX_TIMESTAMP_DRIFT = 300;

	/**
	 * Grace window past expiration in seconds (matches AWS backend).
	 */
	const GRACE_WINDOW_SECONDS = 60;

	/**
	 * Stale per-order lock threshold in seconds.
	 */
	const LOCK_TTL_SECONDS = 30;

	/**
	 * Maximum time to wait for a contended per-order lock in microseconds (2.5s).
	 */
	const LOCK_MAX_WAIT_USEC = 2500000;

	/**
	 * Sleep interval between lock acquisition retries in microseconds (125ms).
	 */
	const LOCK_RETRY_USEC = 125000;

	/**
	 * Register REST API initialization hook.
	 *
	 * @return void
	 */
	public static function register_hooks() {
		add_action( 'rest_api_init', array( __CLASS__, 'register_routes' ) );
	}

	/**
	 * Register REST routes in codi-gw/v1.
	 *
	 * @return void
	 */
	public static function register_routes() {
		register_rest_route(
			self::REST_NAMESPACE,
			'/callback',
			array(
				'methods'             => WP_REST_Server::CREATABLE,
				'callback'            => array( __CLASS__, 'handle_callback' ),
				'permission_callback' => '__return_true',
			)
		);

		register_rest_route(
			self::REST_NAMESPACE,
			'/order-status/(?P<order_id>\d+)',
			array(
				'methods'             => WP_REST_Server::READABLE,
				'callback'            => array( __CLASS__, 'handle_order_status' ),
				'permission_callback' => '__return_true',
				'args'                => array(
					'order_id' => array(
						'required'          => true,
						'validate_callback' => function ( $param ) {
							return is_numeric( $param ) && absint( $param ) > 0;
						},
					),
					'key'      => array(
						'required'          => true,
						'sanitize_callback' => 'sanitize_text_field',
					),
				),
			)
		);
	}

	/**
	 * Handle signed POST callback from the AWS CDK webhook Lambda.
	 *
	 * @param WP_REST_Request $request Incoming REST request.
	 * @return WP_REST_Response
	 */
	public static function handle_callback( WP_REST_Request $request ) {
		$settings = self::get_gateway_settings();
		$secret   = trim( (string) ( $settings['callback_hmac_secret'] ?? '' ) );
		if ( '' === $secret ) {
			return new WP_REST_Response( array( 'error' => 'Gateway callback secret is not configured' ), 500 );
		}

		$timestamp = trim( (string) $request->get_header( 'X-Codi-Timestamp' ) );
		$signature = trim( (string) $request->get_header( 'X-Codi-Signature' ) );
		$raw_body  = (string) $request->get_body();

		if ( '' === $timestamp || '' === $signature || ! preg_match( '/^\d+$/', $timestamp ) ) {
			return new WP_REST_Response( array( 'error' => 'Missing or invalid signature headers' ), 401 );
		}

		if ( abs( time() - intval( $timestamp ) ) > self::MAX_TIMESTAMP_DRIFT ) {
			return new WP_REST_Response( array( 'error' => 'Callback timestamp expired' ), 401 );
		}

		$expected_sig = 'sha256=' . hash_hmac( 'sha256', $timestamp . '.' . $raw_body, $secret );
		if ( ! hash_equals( $expected_sig, $signature ) ) {
			return new WP_REST_Response( array( 'error' => 'Invalid HMAC signature' ), 401 );
		}

		$payload = json_decode( $raw_body, true );
		if ( ! is_array( $payload ) ) {
			return new WP_REST_Response( array( 'error' => 'Malformed JSON payload' ), 400 );
		}

		$order = self::resolve_order_from_payload( $payload );
		if ( ! $order instanceof WC_Order ) {
			return new WP_REST_Response( array( 'error' => 'Order not found' ), 404 );
		}

		$outcome = self::apply_payment_event_locked( $order->get_id(), $payload );
		if ( 'locked_busy' === $outcome ) {
			return new WP_REST_Response(
				array(
					'ok'      => false,
					'outcome' => 'locked_busy',
					'error'   => 'Order is currently busy processing another payment event; retry shortly',
					'orderId' => $order->get_id(),
				),
				503
			);
		}

		$fresh = wc_get_order( $order->get_id() );

		return new WP_REST_Response(
			array(
				'ok'          => true,
				'outcome'     => $outcome,
				'orderId'     => $order->get_id(),
				'orderStatus' => $fresh instanceof WC_Order ? $fresh->get_status() : $order->get_status(),
			),
			200
		);
	}

	/**
	 * Handle customer-facing order status polling with fallback query to AWS GET /charges/{chargeId}.
	 *
	 * @param WP_REST_Request $request Incoming REST request.
	 * @return WP_REST_Response
	 */
	public static function handle_order_status( WP_REST_Request $request ) {
		$order_id     = absint( $request->get_param( 'order_id' ) );
		$provided_key = (string) $request->get_param( 'key' );
		$order        = wc_get_order( $order_id );

		if ( ! $order instanceof WC_Order || '' === $provided_key || ! hash_equals( (string) $order->get_order_key(), $provided_key ) ) {
			return new WP_REST_Response( array( 'error' => 'Forbidden' ), 403 );
		}

		$charge_id         = (string) $order->get_meta( '_codi_charge_id', true );
		$aws_poll_status   = '';
		$needs_review_meta = ( '1' === (string) $order->get_meta( '_codi_needs_review', true ) );

		if ( $order->has_status( array( 'pending', 'failed' ) ) && '' !== $charge_id ) {
			$aws_charge = self::fetch_aws_charge( $charge_id );
			if ( is_array( $aws_charge ) && ! empty( $aws_charge['status'] ) ) {
				$aws_poll_status = strtoupper( sanitize_text_field( (string) $aws_charge['status'] ) );
				if ( in_array( $aws_poll_status, array( 'PAID', 'REVIEW_REQUIRED' ), true ) ) {
					$fallback_payload = array(
						'event'         => $aws_poll_status,
						'chargeId'      => (string) ( $aws_charge['chargeId'] ?? $charge_id ),
						'orderId'       => (string) $order->get_id(),
						'status'        => $aws_poll_status,
						'reason'        => $aws_charge['reason'] ?? ( $aws_charge['reviewReason'] ?? null ),
						'transactionId' => (string) ( $aws_charge['transactionId'] ?? '' ),
						'amount'        => $aws_charge['amount'] ?? (float) $order->get_total(),
						'numRef'        => (string) ( $aws_charge['numRef'] ?? $order->get_meta( '_codi_num_ref', true ) ),
						'datePaid'      => $aws_charge['datePaid'] ?? null,
					);
					$outcome = self::apply_payment_event_locked( $order->get_id(), $fallback_payload );

					// If AWS also logged a duplicate QR payment anomaly prior to this poll, surface it once.
					if ( 'locked_busy' !== $outcome && 'PAID' === $aws_poll_status && ! empty( $aws_charge['anomalies'] ) && is_array( $aws_charge['anomalies'] ) ) {
						$refreshed = wc_get_order( $order->get_id() );
						if ( $refreshed instanceof WC_Order && '1' !== (string) $refreshed->get_meta( '_codi_needs_review', true ) ) {
							foreach ( $aws_charge['anomalies'] as $anomaly ) {
								if ( is_array( $anomaly ) && 'DUPLICATE_PAYMENT_ON_QR' === (string) ( $anomaly['reason'] ?? '' ) ) {
									$dup_payload = array(
										'event'         => 'DUPLICATE_PAYMENT_ON_QR',
										'chargeId'      => $fallback_payload['chargeId'],
										'orderId'       => $fallback_payload['orderId'],
										'status'        => 'PAID',
										'reason'        => 'DUPLICATE_PAYMENT_ON_QR',
										'transactionId' => (string) ( $anomaly['transactionId'] ?? '' ),
										'amount'        => isset( $anomaly['amountCents'] ) ? ( floatval( $anomaly['amountCents'] ) / 100 ) : $fallback_payload['amount'],
										'numRef'        => $fallback_payload['numRef'],
										'datePaid'      => $anomaly['paidAt'] ?? null,
									);
									self::apply_payment_event_locked( $order->get_id(), $dup_payload );
									break;
								}
							}
						}
					}

					$reloaded = wc_get_order( $order->get_id() );
					if ( $reloaded instanceof WC_Order ) {
						$order = $reloaded;
					}
				}
			}
		}

		$expires_at        = absint( $order->get_meta( '_codi_expires_at', true ) );
		$needs_review_meta = ( '1' === (string) $order->get_meta( '_codi_needs_review', true ) );
		$review_reason     = (string) $order->get_meta( '_codi_review_reason', true );
		$tx_id             = (string) $order->get_meta( '_codi_transaction_id', true );
		$num_ref           = (string) $order->get_meta( '_codi_num_ref', true );

		$codi_status = 'PENDING';
		if ( $order->has_status( array( 'processing', 'completed' ) ) ) {
			$codi_status = 'PAID';
		} elseif ( $needs_review_meta || $order->has_status( 'on-hold' ) ) {
			$codi_status = 'REVIEW_REQUIRED';
		} elseif ( 'EXPIRED' === $aws_poll_status || ( $expires_at > 0 && time() > ( $expires_at + self::GRACE_WINDOW_SECONDS ) ) ) {
			$codi_status = 'EXPIRED';
		}

		$response = array(
			'orderId'       => $order->get_id(),
			'orderStatus'   => $order->get_status(),
			'codiStatus'    => $codi_status,
			'needsReview'   => $needs_review_meta,
			'reviewReason'  => $review_reason,
			'transactionId' => $tx_id,
			'numRef'        => $num_ref,
			'expiresAt'     => $expires_at,
		);

		/**
		 * Filter the CoDi order-status REST API response payload.
		 *
		 * Downstream plugins can append custom order confirmation fields
		 * without coupling this gateway plugin to domain-specific metadata.
		 *
		 * @param array    $response Response payload array.
		 * @param WC_Order $order    WooCommerce order object.
		 */
		$response = apply_filters( 'codi_gw_order_status_response', $response, $order );

		$rest_response = new WP_REST_Response( $response, 200 );
		$rest_response->header( 'Cache-Control', 'no-store, no-cache, must-revalidate, max-age=0' );
		$rest_response->header( 'Pragma', 'no-cache' );
		return $rest_response;
	}

	/**
	 * Apply a CoDi payment event using an atomic option lock to prevent callback/polling races.
	 *
	 * Never executes unlocked: retries for a bounded window, recovers stale locks past
	 * LOCK_TTL_SECONDS, and returns 'locked_busy' if contention persists.
	 *
	 * @param int   $order_id WooCommerce order ID.
	 * @param array $payload  Normalized payment event payload.
	 * @return string Transition outcome code.
	 */
	public static function apply_payment_event_locked( int $order_id, array $payload ): string {
		$lock_option = 'codi_gw_lock_' . $order_id;
		$acquired    = false;
		$waited_usec = 0;

		while ( true ) {
			$acquired = add_option( $lock_option, (string) time(), '', 'no' );
			if ( $acquired ) {
				break;
			}

			wp_cache_delete( $lock_option, 'options' );
			$lock_ts = absint( get_option( $lock_option, 0 ) );
			if ( $lock_ts > 0 && ( time() - $lock_ts ) > self::LOCK_TTL_SECONDS ) {
				delete_option( $lock_option );
				$acquired = add_option( $lock_option, (string) time(), '', 'no' );
				if ( $acquired ) {
					break;
				}
			}

			if ( $waited_usec >= self::LOCK_MAX_WAIT_USEC ) {
				break;
			}

			usleep( self::LOCK_RETRY_USEC );
			$waited_usec += self::LOCK_RETRY_USEC;
		}

		if ( ! $acquired ) {
			return 'locked_busy';
		}

		try {
			$order = wc_get_order( $order_id );
			if ( ! $order instanceof WC_Order ) {
				return 'order_not_found';
			}
			return self::apply_payment_event( $order, $payload );
		} finally {
			delete_option( $lock_option );
		}
	}

	/**
	 * Execute the exact WooCommerce state transitions and fire CoDi domain hooks.
	 *
	 * @param WC_Order $order   WooCommerce order.
	 * @param array    $payload Payment event payload.
	 * @return string Outcome identifier.
	 */
	public static function apply_payment_event( WC_Order $order, array $payload ): string {
		$event   = strtoupper( sanitize_text_field( (string) ( $payload['event'] ?? '' ) ) );
		$tx_id   = sanitize_text_field( (string) ( $payload['transactionId'] ?? '' ) );
		$reason  = sanitize_text_field( (string) ( $payload['reason'] ?? '' ) );
		$num_ref = sanitize_text_field( (string) ( $payload['numRef'] ?? $order->get_meta( '_codi_num_ref', true ) ) );
		$amount  = isset( $payload['amount'] ) ? wc_format_decimal( (float) $payload['amount'], 2 ) : wc_format_decimal( (float) $order->get_total(), 2 );

		if ( 'PAID' === $event ) {
			if ( $order->has_status( array( 'pending', 'failed' ) ) ) {
				$order->update_meta_data( '_codi_transaction_id', $tx_id );
				$order->save();
				$order->payment_complete( $tx_id );
				$order->add_order_note(
					sprintf(
						/* translators: 1: numRef, 2: transactionId */
						__( 'Pago CoDi confirmado. Referencia: %1$s | Transacción: %2$s', 'wc-codi-pey-gateway' ),
						$num_ref,
						$tx_id
					)
				);

				/**
				 * Fires after a CoDi payment is confirmed and the order transitions to processing/completed.
				 *
				 * @param WC_Order $order   WooCommerce order object.
				 * @param array    $payload Event payload from callback or polling fallback.
				 */
				do_action( 'codi_gw_payment_confirmed', $order, $payload );
				return 'confirmed';
			}

			if ( $order->has_status( array( 'processing', 'completed' ) ) ) {
				$existing_tx = (string) $order->get_meta( '_codi_transaction_id', true );
				if ( '' === $existing_tx || '' === $tx_id || $existing_tx === $tx_id ) {
					return 'idempotent';
				}

				$order->update_meta_data( '_codi_needs_review', '1' );
				$order->update_meta_data( '_codi_review_reason', 'DUPLICATE_PAYMENT_ON_QR' );
				$order->add_order_note(
					sprintf(
						/* translators: 1: second transactionId, 2: amount, 3: numRef */
						__( 'ALERTA CoDi: Se recibió un pago adicional sobre un pedido ya confirmado. Transacción adicional: %1$s | Monto: %2$s MXN | Referencia: %3$s', 'wc-codi-pey-gateway' ),
						$tx_id,
						$amount,
						$num_ref
					)
				);
				$order->save();
				do_action( 'codi_gw_payment_review_required', $order, $payload );
				return 'duplicate_on_confirmed';
			}

			if ( $order->has_status( 'cancelled' ) ) {
				$order->update_meta_data( '_codi_needs_review', '1' );
				$order->update_meta_data( '_codi_review_reason', 'PAID_ON_CANCELLED_ORDER' );
				if ( '' !== $tx_id && '' === (string) $order->get_meta( '_codi_transaction_id', true ) ) {
					$order->update_meta_data( '_codi_transaction_id', $tx_id );
				}
				$order->add_order_note(
					sprintf(
						/* translators: 1: transactionId, 2: numRef, 3: amount */
						__( 'ALERTA CoDi: Se recibió un pago confirmado sobre un pedido ya cancelado. El pedido se mantiene cancelado para revisión manual. Transacción: %1$s | Referencia: %2$s | Monto: %3$s MXN', 'wc-codi-pey-gateway' ),
						$tx_id,
						$num_ref,
						$amount
					)
				);
				$order->save();

				/**
				 * Fires when a CoDi payment requires manual review.
				 *
				 * @param WC_Order $order   WooCommerce order object.
				 * @param array    $payload Event payload from callback or polling fallback.
				 */
				do_action( 'codi_gw_payment_review_required', $order, $payload );
				return 'paid_on_cancelled';
			}

			return 'ignored_status';
		}

		if ( 'DUPLICATE_PAYMENT_ON_QR' === $event ) {
			$order->update_meta_data( '_codi_needs_review', '1' );
			$order->update_meta_data( '_codi_review_reason', 'DUPLICATE_PAYMENT_ON_QR' );
			$order->add_order_note(
				sprintf(
					/* translators: 1: second transactionId, 2: amount, 3: numRef */
					__( 'ALERTA CoDi: Segundo pago detectado sobre el mismo QR. El pedido conserva su estado confirmado y requiere revisión manual. Segunda transacción: %1$s | Monto: %2$s MXN | Referencia: %3$s', 'wc-codi-pey-gateway' ),
					$tx_id,
					$amount,
					$num_ref
				)
			);
			$order->save();

			do_action( 'codi_gw_payment_review_required', $order, $payload );
			return 'duplicate_payment_on_qr';
		}

		if ( 'REVIEW_REQUIRED' === $event ) {
			$resolved_reason = '' !== $reason ? $reason : 'REVIEW_REQUIRED';
			if (
				'1' === (string) $order->get_meta( '_codi_needs_review', true )
				&& $resolved_reason === (string) $order->get_meta( '_codi_review_reason', true )
				&& '' !== $tx_id
				&& $tx_id === (string) $order->get_meta( '_codi_transaction_id', true )
			) {
				return 'idempotent_review';
			}

			$order->update_meta_data( '_codi_needs_review', '1' );
			$order->update_meta_data( '_codi_review_reason', $resolved_reason );
			if ( '' !== $tx_id ) {
				$order->update_meta_data( '_codi_transaction_id', $tx_id );
			}

			$note = sprintf(
				/* translators: 1: reason, 2: transactionId, 3: amount, 4: numRef */
				__( 'ALERTA CoDi: Pago requiere revisión manual (%1$s). Transacción: %2$s | Monto recibido: %3$s MXN | Referencia: %4$s', 'wc-codi-pey-gateway' ),
				$resolved_reason,
				$tx_id,
				$amount,
				$num_ref
			);

			if ( $order->has_status( array( 'pending', 'failed' ) ) ) {
				$order->save();
				$order->update_status( 'on-hold', $note );
			} else {
				$order->add_order_note( $note );
				$order->save();
			}

			do_action( 'codi_gw_payment_review_required', $order, $payload );
			return 'review_required';
		}

		return 'unknown_event';
	}

	/**
	 * Query AWS GET /charges/{chargeId} as a fallback when callback has not arrived yet.
	 *
	 * @param string $charge_id Charge UUID.
	 * @return array|null
	 */
	protected static function fetch_aws_charge( string $charge_id ) {
		$settings = self::get_gateway_settings();
		$api_base = untrailingslashit( trim( (string) ( $settings['api_base_url'] ?? '' ) ) );
		$gw_token = trim( (string) ( $settings['gateway_api_token'] ?? '' ) );

		if ( '' === $api_base || '' === $gw_token || '' === $charge_id ) {
			return null;
		}

		$response = wp_remote_get(
			$api_base . '/charges/' . rawurlencode( $charge_id ),
			array(
				'timeout' => 10,
				'headers' => array(
					'Accept'          => 'application/json',
					'X-Gateway-Token' => $gw_token,
				),
			)
		);

		if ( is_wp_error( $response ) ) {
			return null;
		}

		if ( 200 !== wp_remote_retrieve_response_code( $response ) ) {
			return null;
		}

		$decoded = json_decode( wp_remote_retrieve_body( $response ), true );
		return is_array( $decoded ) ? $decoded : null;
	}

	/**
	 * Resolve a WooCommerce order by orderId with an HPOS-compatible _codi_charge_id fallback.
	 *
	 * @param array $payload Callback payload.
	 * @return WC_Order|null
	 */
	protected static function resolve_order_from_payload( array $payload ) {
		$order_id = absint( $payload['orderId'] ?? 0 );
		if ( $order_id > 0 ) {
			$order = wc_get_order( $order_id );
			if ( $order instanceof WC_Order ) {
				return $order;
			}
		}

		$charge_id = sanitize_text_field( (string) ( $payload['chargeId'] ?? '' ) );
		if ( '' !== $charge_id ) {
			$orders = wc_get_orders(
				array(
					'limit'      => 1,
					'meta_query' => array(
						array(
							'key'   => '_codi_charge_id',
							'value' => $charge_id,
						),
					),
				)
			);
			if ( ! empty( $orders ) && $orders[0] instanceof WC_Order ) {
				return $orders[0];
			}
		}

		return null;
	}

	/**
	 * Load gateway settings array directly from WooCommerce options.
	 *
	 * @return array
	 */
	protected static function get_gateway_settings(): array {
		$settings = get_option( 'woocommerce_' . WC_CODI_GW_GATEWAY_ID . '_settings', array() );
		return is_array( $settings ) ? $settings : array();
	}
}
