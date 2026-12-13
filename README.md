# WooCommerce CoDi Gateway (Pey + AWS Serverless CDK)

Pasarela de pagos genérica para **WooCommerce** que habilita cobros **CoDi®** en México (**Código QR** y **Notificación Push**) mediante un backend serverless en **AWS** (API Gateway HTTP API + AWS Lambda Python 3.12 + DynamoDB + SSM Parameter Store) conectado a la API de **Pey**.

> **Aviso de marca e independencia:** Este es un proyecto de integración de código abierto independiente. No está afiliado, patrocinado ni respaldado oficialmente por **Pey** ni por **Banco de México**.

---

## Arquitectura

```mermaid
flowchart LR
    subgraph WP["WordPress / WooCommerce (Checkout Clásico, Blocks y HPOS)"]
        WC["WC_Codi_Pey_Gateway<br/>process_payment()"]
        REST["WC_Codi_Pey_REST<br/>/wp-json/codi-gw/v1/callback<br/>/wp-json/codi-gw/v1/order-status/{id}"]
        POLL["codi-checkout-poll.js<br/>Thank You / Order Pay"]
    end

    subgraph AWS["AWS Serverless Backend (CDK Python)"]
        APIGW["API Gateway HTTP API<br/>$default stage"]
        L1["CreateChargeFn<br/>POST /charges"]
        L2["PeyWebhookFn<br/>POST /webhooks/pey"]
        L3["GetChargeFn<br/>GET /charges/{chargeId}"]
        DDB[("DynamoDB<br/>CodiChargesTable + 3 GSIs<br/>WebhookEventsTable (TTL 30d)")]
        SSM["AWS SSM Parameter Store<br/>SecureString Secrets"]
    end

    PEY["Pey CoDi API &<br/>Standard Webhooks"]
    BANK["App Bancaria CoDi<br/>(México)"]

    WC -->|"POST /charges<br/>X-Gateway-Token"| APIGW --> L1
    L1 -->|"Bearer PEY_API_KEY"| PEY
    L1 --> DDB
    POLL -->|"GET /order-status/{id}?key=..."| REST
    REST -->|"Fallback GET /charges/{id}<br/>X-Gateway-Token"| APIGW --> L3 --> DDB
    BANK -->|"Pago SPEI / CoDi"| PEY
    PEY -->|"POST /webhooks/pey<br/>Standard Webhooks HMAC"| APIGW --> L2
    L2 --> DDB
    L2 -->|"POST /wp-json/codi-gw/v1/callback<br/>X-Codi-Timestamp + X-Codi-Signature"| REST
    SSM -.->|"Secrets solo en AWS"| L1 & L2 & L3
```

---

## Características principales

- **Cero secretos de Pey en WordPress:** `PEY_API_KEY` y `PEY_WEBHOOK_SECRET` viven exclusivamente en **AWS SSM Parameter Store** (`SecureString`). WordPress solo almacena `api_base_url`, `gateway_api_token` y `callback_hmac_secret`.
- **Dos modalidades CoDi:**
  - **Código QR (`qr`):** Genera QR PNG y cadena CoDi, normalizando respuestas raw base64 o `data:image/*`.
  - **Notificación Push (`pn`):** Envía solicitud de cobro a un celular mexicano de 10 dígitos (almacenando únicamente el número enmascarado en metadatos del pedido).
- **Compatibilidad moderna con WooCommerce:**
  - **Checkout Clásico** (`payment_fields()` + `validate_fields()`).
  - **WooCommerce Checkout Block** (`AbstractPaymentMethodType` + JS sin compilación sobre `window.wp.element.createElement` y `window.wc.wcBlocksRegistry.registerPaymentMethod`).
  - **HPOS (`custom_order_tables`)** declarado explícitamente vía `FeaturesUtil::declare_compatibility(...)` y persistencia exclusivamente con `$order->get_meta()` / `$order->update_meta_data()`.
- **Resiliencia e idempotencia:**
  - Verificación Standard Webhooks en Lambda y firma HMAC-SHA256 (`sha256=HMAC(timestamp + "." + raw_body)`) con tolerancia de ±300 s hacia WordPress.
  - Deduplicación por `webhook-id` y `transactionId` en DynamoDB (`WebhookEventsTable`).
  - Ventana de gracia de 60 segundos posterior a `expiresAt` antes de marcar `EXPIRED` o `PAID_AFTER_EXPIRATION`.
  - **Polling fallback:** Si el callback no ha llegado aún, `GET /wp-json/codi-gw/v1/order-status/{order_id}?key=...` consulta `GET /charges/{chargeId}` en AWS y ejecuta exactamente las mismas transiciones y hooks.

---

## Requisitos previos

- **AWS:** Cuenta AWS, AWS CLI v2 configurado, AWS CDK v2 (`npm install -g aws-cdk`), Python 3.12+.
- **WordPress:** WordPress 6.4+, WooCommerce 8.0+, PHP 8.1+, y URL **HTTPS** pública para recibir callbacks desde AWS.
- **Pey:** Cuenta activa con `PEY_API_KEY` y `PEY_WEBHOOK_SECRET` (`whsec_...`).

---

## 1. Despliegue del Backend AWS (CDK)

### 1.1 Crear entorno virtual e instalar dependencias

```bash
python3 -m venv cdk/.venv
cdk/.venv/bin/pip install -r cdk/requirements.txt -r cdk/requirements-dev.txt
```

### 1.2 Empaquetar Lambdas (sin Docker)

```bash
cdk/.venv/bin/python cdk/scripts/bundle_lambdas.py
```

Esto genera `cdk/lambda_build/` con los módulos Python y la librería `standardwebhooks` pura en Python.

### 1.3 Configurar `AWS_REGION` y desplegar con CDK

Asegúrate de exportar la región objetivo mediante `AWS_REGION` (o `CDK_DEFAULT_REGION`) antes de ejecutar bootstrap/deploy:

```bash
export AWS_REGION=us-east-1
export CDK_DEFAULT_REGION="${AWS_REGION}"

cd cdk
npx aws-cdk bootstrap
npx aws-cdk deploy
cd ..
```

Guarda los valores de salida de CloudFormation:
- `ApiBaseUrl` (sin barra final)
- `PeyWebhookUrl` (`<ApiBaseUrl>/webhooks/pey`)
- `SsmParamPrefix` (por defecto `/codi-gateway`)

### 1.4 Cargar secretos en AWS SSM Parameter Store

Ejecuta el script interactivo en la misma `AWS_REGION` donde desplegaste el stack:

```bash
AWS_REGION=us-east-1 bash cdk/scripts/setup_ssm_params.sh
```

El script crea 4 parámetros `SecureString` bajo `/codi-gateway/`:
- `/codi-gateway/pey-api-key` (`PEY_API_KEY`)
- `/codi-gateway/pey-webhook-secret` (`PEY_WEBHOOK_SECRET`, formato `whsec_...`)
- `/codi-gateway/gateway-api-token` (token compartido WordPress → AWS, auto-generable)
- `/codi-gateway/callback-hmac-secret` (secreto HMAC compartido AWS → WordPress, auto-generable)

Configura `PeyWebhookUrl` en el panel de webhooks de Pey suscribiéndote a `codi.qr.payment_received` y `codi.pn.payment_received`.

### 1.5 Prueba de humo en vivo (opcional)

```bash
cdk/.venv/bin/python cdk/scripts/smoke_test_live.py \
  --api-url "https://<tu-api-id>.execute-api.us-east-1.amazonaws.com" \
  --token "<GATEWAY_API_TOKEN>" \
  --mode qr \
  --amount 0.01
```

---

## 2. Instalación del Plugin de WordPress

### 2.1 Construir el archivo ZIP instalable

```bash
bash scripts/package_plugin.sh
```

Genera `dist/wc-codi-pey-gateway.zip` con la estructura raíz `wc-codi-pey-gateway/wc-codi-pey-gateway.php`.

### 2.2 Instalar y configurar en WooCommerce

1. En WordPress Admin ve a **Plugins → Añadir nuevo → Subir plugin** y sube `dist/wc-codi-pey-gateway.zip`.
2. Activa **WooCommerce CoDi Gateway (Pey)**.
3. Verifica que la moneda de tu tienda esté configurada en **Peso mexicano (`MXN`)**.
4. Ve a **WooCommerce → Ajustes → Pagos → CoDi (QR y Notificación Push)**:
   - **Habilitar:** Sí.
   - **URL base del Gateway AWS:** Salida `ApiBaseUrl` de CDK (sin `/` final).
   - **Token del Gateway (`X-Gateway-Token`):** Valor de `/codi-gateway/gateway-api-token`.
   - **Secreto HMAC de Callback:** Valor de `/codi-gateway/callback-hmac-secret`.
   - **Modo predeterminado / Expiración (`>= 360` s) / Prefijo de concepto (`<= 40` caracteres totales).**

---

## 3. Máquina de estados, metadatos y hooks de extensión

### Transiciones de estado en WooCommerce

| Evento entrante | Estado previo del pedido | Acción en WooCommerce | Hook disparado |
| :--- | :--- | :--- | :--- |
| `PAID` | `pending` o `failed` | Guarda `_codi_transaction_id`, llama `$order->payment_complete($tx_id)`, agrega nota | `codi_gw_payment_confirmed` |
| `PAID` | `processing` / `completed` (mismo tx) | Idempotente (200 OK sin cambios) | — |
| `PAID` | `cancelled` | Mantiene `cancelled`, `_codi_needs_review = '1'`, `_codi_review_reason = 'PAID_ON_CANCELLED_ORDER'` | `codi_gw_payment_review_required` |
| `DUPLICATE_PAYMENT_ON_QR` | `processing` / `completed` | Conserva estado confirmado, `_codi_needs_review = '1'`, `_codi_review_reason = 'DUPLICATE_PAYMENT_ON_QR'` | `codi_gw_payment_review_required` |
| `REVIEW_REQUIRED` | `pending` o `failed` | Pasa a `on-hold`, `_codi_needs_review = '1'`, `_codi_review_reason = <reason>` | `codi_gw_payment_review_required` |

### Metadatos HPOS del pedido (`$order->get_meta(...)`)

- `_codi_charge_id`
- `_codi_mode` (`qr` o `pn`)
- `_codi_num_ref`
- `_codi_expires_at`
- `_codi_qr_image`
- `_codi_qr_string`
- `_codi_id`
- `_codi_phone_masked`
- `_codi_transaction_id`
- `_codi_needs_review` (`'0'` o `'1'`)
- `_codi_review_reason`

### Hooks para plugins consumidores

```php
// 1. Al confirmarse el pago (callback o polling fallback)
add_action( 'codi_gw_payment_confirmed', function ( WC_Order $order, array $payload ) {
    // Emitir folio, boleto, licencia o notificación personalizada.
}, 10, 2 );

// 2. Al detectarse anomalía (monto, referencia, pago tardío, duplicado o pedido cancelado)
add_action( 'codi_gw_payment_review_required', function ( WC_Order $order, array $payload ) {
    // Alertar a administración.
}, 10, 2 );

// 3. Extender la respuesta JSON de GET /wp-json/codi-gw/v1/order-status/{order_id}
add_filter( 'codi_gw_order_status_response', function ( array $response, WC_Order $order ) {
    // Ejemplo: $response['customPassUrl'] = '...';
    return $response;
}, 10, 2 );
```

---

## 4. Pruebas automatizadas

```bash
# Suite completa Python (dominio, handlers, CDK assertions y contrato del plugin WP)
cdk/.venv/bin/pytest cdk/tests/ -v -W error

# Validación de sintaxis JavaScript (zero-build)
node --check wordpress-plugin/wc-codi-pey-gateway/assets/js/codi-blocks.js
node --check wordpress-plugin/wc-codi-pey-gateway/assets/js/codi-checkout-poll.js
```

---

## 5. Matriz de licencias

| Componente | Ruta | Licencia |
| :--- | :--- | :--- |
| Backend AWS CDK, Lambdas, scripts y pruebas | `cdk/`, `scripts/`, [`LICENSE`](LICENSE) | **MIT License** |
| Plugin de WordPress / WooCommerce | `wordpress-plugin/wc-codi-pey-gateway/`, [`LICENSE`](wordpress-plugin/wc-codi-pey-gateway/LICENSE) | **GPLv2-or-later** |
| Dependencias de terceros (`aws-cdk-lib`, `constructs`, `boto3`, `standardwebhooks`) | `cdk/requirements.txt` | **Apache-2.0 / MIT** |
