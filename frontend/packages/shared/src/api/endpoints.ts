import type { ApiClient } from './client'
import { seg } from './client'
import type { AccountEdit, RevealedCard } from '../delivery'
import type {
  RecentPurchase,
  AfterSales,
  AfterSalesInput,
  CartQuote,
  CheckoutLineInput,
  CheckoutResult,
  CheckoutView,
  PaymentChannel,
  UsdtPayView,
  Article,
  ArticleSummary,
  AnnouncementDetail,
  AnnouncementItem,
  CatalogSort,
  InstantResult,
  LookupOrder,
  PowChallenge,
  PowScope,
  PowSolution,
  SiteInfo,
  AdminOrder,
  AdminOrderDetail,
  AdminProduct,
  AdminVariant,
  AdminVariantInput,
  AdminProductInput,
  AdminStats,
  AgentInfo,
  AgentStatus,
  AgentStatusValue,
  Attachment,
  AuditRow,
  CardImportResult,
  CardRow,
  CardStatus,
  Category,
  Conversation,
  ConversationFilter,
  Locale,
  Message,
  MessageQuery,
  Order,
  OrderStatus,
  Paginated,
  Product,
  ProductStatus,
  ProductSummary,
  QuoteCardPayload,
  QuoteInput,
  ReplyTemplate,
  ReplyTemplateInput,
  SendMessageBody,
  User,
  LedgerRow,
  MarkupKind,
  PayoutAccount,
  PriceChange,
  PromoPreview,
  ResellerApplyResult,
  ResellerMe,
  ResellerOrder,
  ResellerPayout,
  ResellerDomain,
  ResellerDomains,
  ResellerProduct,
  ResellerStats,
  I18nText,
  CardOtp,
  DirectOrderInfo,
  SmsView,
  TwoFactorChallenge,
  TwoFactorSetup,
  Passkey,
  PasskeyAnswer,
  PasskeyOptions,
  PasskeyStatus,
  TwoFactorStatus,
  HalfCheck,
  HalfCheckRequired,
} from '../types'

/** `DEFAULT_CHANNEL` in `backend/app/modules/payments/channels.py`: the recommended way to pay. */
export const DEFAULT_PAY_CHANNEL = 'zpay_alipay'
// `isUsdtChannel` lived here and tested `usdt_` only, which read a USDC channel as a card payment.
// Use `isCryptoChannel` from ./payChannels (both coins, every BEpusdt network).

/** ADR-093 */
export interface DeliveryInput {
  text: string
  attachment_ids: string[]
}
export type AfterSalesPeriodInput = { hours: number } | { months: number }

export interface UploadOptions {
  kind: 'image' | 'voice' | 'file'
  /** voice only, ≤ 60000 */
  durationMs?: number
  filename?: string
}

export function uploadForm(file: Blob, o: UploadOptions): FormData {
  const fd = new FormData()
  const name = o.filename ?? (o.kind === 'voice' ? 'voice' : o.kind === 'file' ? 'message.txt' : 'image')
  fd.append('file', file, name)
  fd.append('kind', o.kind)
  if (o.kind === 'voice' && o.durationMs !== undefined) {
    fd.append('duration_ms', String(Math.min(60000, Math.max(0, Math.round(o.durationMs)))))
  }
  return fd
}

/** Buyer / public endpoints. */
export function createBuyerApi(c: ApiClient) {
  return {
    auth: {
      register: (b: {
        email: string
        password: string
        display_name: string
        locale: Locale
        pow?: PowSolution
        /** v5 */
        email_code?: string
        agree_terms?: boolean
        turnstile_token?: string
      }) => c.post<User>('/auth/register', b, { skipAuthHandler: true }),
      /** `email` also accepts an instant-account login handle (`u-xxxxxxx`). */
      /** An account with two-factor login gets a `TwoFactorChallenge` instead of a session. */
      login: (b: { email: string; password: string; pow?: PowSolution; turnstile_token?: string }) =>
        c.post<User | TwoFactorChallenge>('/auth/login', b, { skipAuthHandler: true }),
      /** Second step: the pending token plus an authenticator code or a recovery code. */
      loginSecondFactor: (b: { pending_token: string; code: string }) =>
        c.post<User>('/auth/login/2fa', b, { skipAuthHandler: true }),
      logout: () => c.post<void>('/auth/logout', undefined, { skipAuthHandler: true }),
      me: () => c.get<User>('/auth/me', undefined, { skipAuthHandler: true }),
      /** v5 §5.2: 204 always (no user enumeration). */
      emailCode: (b: { email: string; purpose: 'register' | 'reset'; turnstile_token?: string }) =>
        c.post<void>('/auth/email-code', b, { skipAuthHandler: true }),
      passwordReset: (b: { email: string; code: string; new_password: string; turnstile_token?: string }) =>
        c.post<void>('/auth/password-reset', b, { skipAuthHandler: true }),
      /** v5 §5.3: full-page navigation target (302 to Google). `next` must be a relative path. */
      googleStartUrl: (next: string, agree = false) =>
        c.url('/auth/oauth/google/start', agree ? { next, agree: 1 } : { next }),
      /** v3: one-tap instant account; the credentials are returned once. */
      instant: (b: { pow: PowSolution; turnstile_token?: string }) =>
        c.post<InstantResult>('/auth/instant', b, { skipAuthHandler: true }),
    },
    /** v3: brand, announcement, defaults, fixed pages. */
    chatActions: {
      recall: (id: number) => c.post<Message>(`/chat/messages/${id}/recall`, {}),
      pin: (id: number, pinned: boolean) => c.post<Message>(`/chat/messages/${id}/pin`, { pinned }),
      /** v11 W2: edit own text message (≤ 48 h). */
      edit: (id: number, text: string) => c.patch<Message>(`/chat/messages/${id}`, { text }),
    },
    site: () => c.get<SiteInfo>('/site'),
    pow: {
      challenge: (scope: PowScope) => c.get<PowChallenge>('/pow/challenge', { scope }),
    },
    /** Optional two-factor login (TOTP) of the signed-in account. */
    twoFactor: {
      status: () => c.get<TwoFactorStatus>('/me/2fa'),
      /** The secret, its URI and a server-drawn QR are returned once. */
      setup: (b: { password?: string }) => c.post<TwoFactorSetup>('/me/2fa/setup', b),
      enable: (b: { code: string }) =>
        c.post<{ enabled: true; recovery_codes: string[] }>('/me/2fa/enable', b),
      disable: (b: { code: string }) => c.post<void>('/me/2fa/disable', b),
      recoveryCodes: (b: { code: string }) =>
        c.post<{ recovery_codes: string[] }>('/me/2fa/recovery-codes', b),
    },
    me: {
      update: (b: { display_name?: string; locale?: Locale }) => c.patch<User>('/me', b),
      /** Password change only; the email changes through emailChange + confirmEmailChange (S6). */
      credentials: (b: { current_password?: string; new_password: string }) =>
        c.post<User>('/me/credentials', b),
      /** Mails a code to the NEW address; always `{sent: true}` (taken addresses get nothing). */
      emailChange: (b: { email: string; current_password?: string }) =>
        c.post<{ sent: boolean }>('/me/email-change', b),
      confirmEmailChange: (b: { email: string; code: string }) =>
        c.post<User>('/me/email-change/confirm', b),
      remove: (b: { password?: string; confirm: 'DELETE' }) => c.post<void>('/me/delete', b),
      /** v8b: server re-encodes to a 256 px square; input <= 2 MB. */
      setAvatar: (file: Blob) => {
        const fd = new FormData()
        fd.append('file', file, 'avatar')
        return c.request<User>('PUT', '/me/avatar', { form: fd })
      },
      removeAvatar: () => c.delete<User>('/me/avatar'),
      /** v11: pick a generic avatar (`p01`..`p16`); drops an uploaded picture. */
      setAvatarPreset: (preset: string) => c.put<User>('/me/avatar/preset', { preset }),
      /** v9 §8: highest announcement version this user acknowledged (follows them across devices). */
      announcementAck: () => c.get<{ version: number }>('/me/announcement-ack'),
      acknowledgeAnnouncement: (version: number) => c.post<{ version: number }>('/me/announcement-ack', { version }),
    },
    categories: () => c.get<Category[]>('/categories'),
    products: (q: { q?: string; category?: string; sort?: CatalogSort; page?: number; page_size?: number }) =>
      c.get<Paginated<ProductSummary>>('/products', q),
    /** v11 W3: announcements (news). Read state needs a session; guests get `read: null`. */
    announcements: {
      list: (q: { page?: number; page_size?: number } = {}) =>
        c.get<Paginated<AnnouncementItem> & { unread: number | null }>('/announcements', q),
      get: (id: string) => c.get<AnnouncementDetail>(`/announcements/${seg(id)}`),
      markRead: (id: string) => c.post<void>(`/announcements/${seg(id)}/read`, {}),
      markAllRead: () => c.post<void>('/announcements/read-all', {}),
    },
    /** v3: summaries for ≤20 ids, in the given order (recently viewed). */
    productsByIds: (ids: readonly string[]) =>
      c.get<{ items: ProductSummary[] }>('/products', { ids: ids.slice(0, 20).join(',') }),
    recommended: (q: { for?: string; recent?: readonly string[]; limit?: number }) =>
      c.get<{ items: ProductSummary[] }>('/products/recommended', {
        for: q.for,
        recent: q.recent?.length ? q.recent.slice(0, 20).join(',') : undefined,
        limit: q.limit ?? 8,
      }),
    product: (id: string) => c.get<Product>(`/products/${seg(id)}`),
    /** orders delivered in the last hour: product, option, time, masked buyer (owner request 2026-11-18) */
    recentPurchases: () => c.get<{ items: RecentPurchase[] }>('/recent-purchases'),
    articles: {
      list: (q: { category?: string; page?: number; page_size?: number } = {}) =>
        c.get<Paginated<ArticleSummary>>('/articles', q),
      get: (slug: string) => c.get<Article>(`/articles/${seg(slug)}`),
    },
    lookup: {
      find: (b: { order_no: string; access_code: string; pow: PowSolution }, turnstileToken?: string) =>
        c.post<LookupOrder>('/lookup', b, {
          skipAuthHandler: true,
          ...(turnstileToken ? { headers: { 'X-Turnstile-Token': turnstileToken } } : {}),
        }),
      reveal: (b: { order_no: string; access_code: string }) =>
        c.post<{ cards: { id: string; code: string }[] }>('/lookup/reveal', b, { skipAuthHandler: true }),
    },
    supportStatus: () => c.get<AgentStatus>('/support/status'),
    conversations: {
      open: (product_id?: string) =>
        c.post<Conversation>('/conversations', product_id ? { product_id } : {}),
      list: () => c.get<Conversation[]>('/conversations'),
      messages: (id: string, q: MessageQuery = {}) =>
        c.get<Message[]>(`/conversations/${seg(id)}/messages`, { ...q }),
      send: (id: string, b: SendMessageBody) =>
        c.post<Message>(`/conversations/${seg(id)}/messages`, b),
      read: (id: string, message_id: number) =>
        c.post<void>(`/conversations/${seg(id)}/read`, { message_id }),
      pins: (id: string) => c.get<Message[]>(`/conversations/${seg(id)}/pins`),
      /** keep this thread at the top of my own list (owner 2026-12-11); idempotent */
      pin: (id: string, on: boolean) =>
        on
          ? c.put<Conversation>(`/conversations/${seg(id)}/pin`)
          : c.delete<Conversation>(`/conversations/${seg(id)}/pin`),
      typing: (id: string) => c.post<void>(`/conversations/${seg(id)}/typing`),
    },
    upload: (file: Blob, o: UploadOptions) => c.upload<Attachment>('/uploads', uploadForm(file, o)),
    quotes: {
      accept: (id: string) => c.post<Order>(`/quotes/${seg(id)}/accept`),
    },
    /** issue #27: half-price eligibility check BEFORE payment. The session is sealed server side. */
    halfChecks: {
      required: (product_id: string, variant_id?: string | null) =>
        c.get<HalfCheckRequired>('/half-checks/required', { product_id, ...(variant_id ? { variant_id } : {}) }),
      /** `pow`: an instant (guest) buyer solves a `halfcheck` proof of work for every check (issue #131). */
      create: (product_id: string, variant_id?: string | null, session?: string | null, pow?: PowSolution | null) =>
        c.post<HalfCheck>('/half-checks', {
          product_id,
          ...(variant_id ? { variant_id } : {}),
          ...(session ? { session } : {}),
          ...(pow ? { pow } : {}),
        }),
    },
    orders: {
      /** `src` = traffic attribution tag from a direct buy link (`[a-z0-9_-]{0,32}`). */
      create: (
        product_id: string,
        qty: number,
        src?: string | null,
        buyer_input?: string | null,
        promo_code?: string | null,
        variant_id?: string | null,
        /** upstream_direct only: the buyer's account session text; sealed by the server at once */
        session?: string | null,
        /** half-price plans: the passed eligibility check of this buyer (issue #27) */
        half_check_id?: string | null,
        /** a `manual` check is decided by staff after payment: the buyer confirmed that */
        half_check_confirm?: boolean,
        /** upstream_direct: the buyer lets support see the session if the top-up fails */
        share_session?: boolean,
        /** pre-order products: the buyer confirmed the delivery window (U10) */
        preorder_ack?: boolean,
      ) =>
        c.post<Order>('/orders', {
          product_id,
          qty,
          ...(preorder_ack ? { preorder_ack: true } : {}),
          ...(session ? { session } : {}),
          ...(session && share_session ? { share_session: true } : {}),
          ...(half_check_id ? { half_check_id } : {}),
          ...(half_check_id && half_check_confirm ? { half_check_confirm: true } : {}),
          ...(variant_id ? { variant_id } : {}),
          ...(promo_code ? { promo_code } : {}),
          ...(src ? { src } : {}),
          ...(buyer_input !== undefined ? { buyer_input } : {}),
        }),
      /**
       * upstream_direct (issue #191): start the account check as soon as the session is pasted. It
       * creates nothing; the order that follows uses its answer. Rejects like `create` would.
       */
      directPrecheck: (product_id: string, variant_id: string | null, session: string) =>
        c.post<{ status: 'passed' }>('/orders/direct-precheck', { product_id, ...(variant_id ? { variant_id } : {}), session }),
      /** v4 §3: buyer cancel (whole checkout for member orders). 409 already_paid / 503 retry. */
      cancel: (id: string, reason?: string) =>
        c.post<Order>(`/orders/${seg(id)}/cancel`, reason ? { reason } : {}),
      /** v4 §4: fix the order information while pending_payment / paid. */
      setInput: (id: string, buyer_input: string) =>
        c.patch<Order>(`/orders/${seg(id)}/input`, { buyer_input }),
      list: (q: { page?: number; page_size?: number } = {}) => c.get<Paginated<Order>>('/orders', q),
      get: (id: string) => c.get<Order>(`/orders/${seg(id)}`),
      pay: (id: string, channel: string = DEFAULT_PAY_CHANNEL) =>
        c.post<{ pay_url: string }>(`/orders/${seg(id)}/pay`, { channel }, { repeatable: true }),
      /** ADR-092: put a promo code on an unpaid order, or take it off. */
      applyPromo: (id: string, code: string, turnstileToken?: string) =>
        c.post<Order>(`/orders/${seg(id)}/promo`, { code }, {
          ...(turnstileToken ? { headers: { 'X-Turnstile-Token': turnstileToken } } : {}),
        }),
      removePromo: (id: string) => c.delete<Order>(`/orders/${seg(id)}/promo`),
      reveal: (id: string) => c.post<{ secrets: string[]; cards: RevealedCard[] }>(`/orders/${seg(id)}/reveal`),
      /** ADR-089: note what was changed on a delivered account; an empty edit removes the notes. */
      saveEdit: (id: string, card: string, e: AccountEdit) =>
        c.put<{ updated_at: string | null }>(`/orders/${seg(id)}/cards/${seg(card)}/edit`, { fields: e.fields, totp: e.totp, note: e.note }),
      /** v12 M3: live 3DS one-time codes of the order's own cards (owner only; empty when none). */
      cardOtp: (id: string) => c.get<{ items: CardOtp[] }>(`/orders/${seg(id)}/card-otp`),
      /** v12 M3: masked account, plan and state of a direct order (owner only). */
      direct: (id: string) => c.get<DirectOrderInfo>(`/orders/${seg(id)}/direct`),
      /** ADR-057: state of an SMS-code order (owner only). */
      sms: (id: string) => c.get<SmsView>(`/orders/${seg(id)}/sms`),
      /** ADR-057: start the first number or swap to another one. */
      smsNumber: (id: string) => c.post<SmsView>(`/orders/${seg(id)}/sms/number`),
      /** v12 M3: supply a fresh session for a paid direct order whose first one expired or was refused. */
      directSession: (id: string, session: string, share_session = false) =>
        c.post<{ ok: boolean; started?: boolean }>(`/orders/${seg(id)}/direct-session`, share_session ? { session, share_session: true } : { session }),
      confirm: (id: string) => c.post<Order>(`/orders/${seg(id)}/confirm`),
      /** v9 §6: remind the seller about a paid manual order (30 min cooldown, max 3). */
      expedite: (id: string) => c.post<Order>(`/orders/${seg(id)}/expedite`),
      afterSales: (id: string, b: AfterSalesInput) => c.post<AfterSales>(`/orders/${seg(id)}/after-sales`, b),
    },
    /** v5.2 §7: data of the USDT pay page (owner only; 404 when no attempt exists). */
    epayPay: (no: string) => c.get<import('../types').EpayPaymentView>(`/pay/epay/${seg(no)}`),
    usdtPay: (no: string) => c.get<UsdtPayView>(`/pay/usdt/${seg(no)}`),
    /** v4 §1 */
    paymentChannels: () => c.get<PaymentChannel[]>('/site/payment-channels'),
    /** v4 §2: server truth for cart lines (no login needed). */
    cartQuote: (items: readonly CheckoutLineInput[], promo_code?: string | null) =>
      c.post<CartQuote>('/cart/quote', promo_code ? { items, promo_code } : { items }),
    /** v5 §6: preview only; the server recomputes at order creation. */
    promoValidate: (
      b: { code: string; items: { product_id: string; qty: number; variant_id?: string }[] },
      turnstileToken?: string,
    ) =>
      c.post<PromoPreview>('/promo/validate', b, {
        ...(turnstileToken ? { headers: { 'X-Turnstile-Token': turnstileToken } } : {}),
      }),
    checkout: {
      create: (
        items: readonly CheckoutLineInput[],
        source?: string | null,
        promo_code?: string | null,
        /** the cart holds pre-order lines and the buyer confirmed their windows (U10) */
        preorder_ack?: boolean,
      ) =>
        c.post<CheckoutResult>('/checkout', {
          items,
          ...(preorder_ack ? { preorder_ack: true } : {}),
          ...(source ? { source } : {}),
          ...(promo_code ? { promo_code } : {}),
        }),
      get: (no: string) => c.get<CheckoutView>(`/checkouts/${seg(no)}`),
      pay: (no: string, channel: string = DEFAULT_PAY_CHANNEL) =>
        c.post<{ pay_url: string }>(`/checkouts/${seg(no)}/pay`, { channel }, { repeatable: true }),
      cancel: (no: string, reason?: string) =>
        c.post<CheckoutView>(`/checkouts/${seg(no)}/cancel`, reason ? { reason } : {}),
    },
    reseller: {
      me: () => c.get<ResellerMe | null>('/reseller/me'),
      apply: (b: { slug: string; store_name: string; contact?: string; turnstile_token?: string }) =>
        c.post<ResellerApplyResult>('/reseller/apply', b),
      update: (b: {
        store_name?: string
        logo_url?: string | null
        welcome_i18n?: Partial<I18nText>
        contact?: string | null
        markup_kind?: MarkupKind
        markup_value?: number
        payout_account?: PayoutAccount | null
      }) => c.patch<ResellerMe>('/reseller/me', b),
      products: (q: { q?: string; page?: number; page_size?: number } = {}) =>
        c.get<Paginated<ResellerProduct>>('/reseller/products', q),
      setProduct: (id: string, b: { markup_kind?: MarkupKind; markup_value?: number; hidden?: boolean }) =>
        c.put<ResellerProduct>(`/reseller/products/${seg(id)}`, b),
      resetProduct: (id: string) => c.delete<void>(`/reseller/products/${seg(id)}`),
      orders: (q: { page?: number; page_size?: number } = {}) => c.get<Paginated<ResellerOrder>>('/reseller/orders', q),
      stats: () => c.get<ResellerStats>('/reseller/stats'),
      domains: () => c.get<ResellerDomains>('/reseller/domains'),
      addDomain: (hostname: string) => c.post<ResellerDomain>('/reseller/domains', { hostname }),
      refreshDomain: (id: string) => c.post<ResellerDomain>(`/reseller/domains/${seg(id)}/refresh`),
      removeDomain: (id: string) => c.delete<void>(`/reseller/domains/${seg(id)}`),
      payouts: () => c.get<ResellerPayout[] | Paginated<ResellerPayout>>('/reseller/payouts'),
      requestPayout: (amount_minor: number) => c.post<ResellerPayout>('/reseller/payouts', { amount_minor }),
    },
    streamUrl: () => c.url('/stream'),
  }
}
export type BuyerApi = ReturnType<typeof createBuyerApi>

/** Staff endpoints under /admin (role agent or admin). */
export function createAdminApi(c: ApiClient) {
  const buyer = createBuyerApi(c)
  return {
    auth: buyer.auth,
    /** Staff passkeys (ADR-084). */
    passkeys: {
      loginOptions: () => c.post<PasskeyOptions>('/auth/passkey/options', {}, { skipAuthHandler: true }),
      login: (b: PasskeyAnswer) => c.post<User>('/auth/passkey/login', b, { skipAuthHandler: true }),
      status: () => c.get<PasskeyStatus>('/me/passkeys'),
      /** First passkey: password (and code, when two-factor login is on). Later ones: confirmation. */
      options: (b: { password?: string; code?: string; security_key?: boolean }) => c.post<PasskeyOptions>('/me/passkeys/options', b),
      add: (b: PasskeyAnswer & { name: string }) => c.post<Passkey>('/me/passkeys', b),
      rename: (id: string, name: string) => c.patch<Passkey>(`/me/passkeys/${seg(id)}`, { name }),
      remove: (id: string) => c.delete<void>(`/me/passkeys/${seg(id)}`),
      setRequired: (required: boolean) => c.put<{ required: boolean }>('/me/passkeys/required', { required }),
    },
    twoFactor: buyer.twoFactor,
    chatActions: buyer.chatActions,
    product: buyer.product,
    categories: buyer.categories,
    upload: buyer.upload,
    stats: () => c.get<AdminStats>('/admin/stats'),
    products: {
      list: (q: { q?: string; status?: ProductStatus | ''; page?: number; page_size?: number }) =>
        c.get<Paginated<AdminProduct>>('/admin/products', q),
      create: (b: AdminProductInput) => c.post<AdminProduct>('/admin/products', b),
      update: (id: string, b: Partial<AdminProductInput>) =>
        c.patch<AdminProduct>(`/admin/products/${seg(id)}`, b),
      remove: (id: string) => c.delete<void>(`/admin/products/${seg(id)}`),
      uploadImage: (id: string, file: Blob, filename = 'image') => {
        const fd = new FormData()
        fd.append('file', file, filename)
        return c.upload<{ url: string }>(`/admin/products/${seg(id)}/images`, fd)
      },
      importCards: (id: string, lines: string) =>
        c.post<CardImportResult>(`/admin/products/${seg(id)}/cards/import`, { lines }),
      cards: (id: string, q: { status?: CardStatus | ''; page?: number; page_size?: number }) =>
        c.get<Paginated<CardRow>>(`/admin/products/${seg(id)}/cards`, q),
      /** v11 W1: product variants (SKUs). */
      variants: {
        list: (id: string) => c.get<{ items: AdminVariant[] }>(`/admin/products/${seg(id)}/variants`),
        create: (id: string, b: AdminVariantInput) =>
          c.post<AdminVariant>(`/admin/products/${seg(id)}/variants`, b),
        update: (id: string, vid: string, b: Partial<AdminVariantInput>) =>
          c.patch<AdminVariant>(`/admin/products/${seg(id)}/variants/${seg(vid)}`, b),
        /** v11: move available product-level cards (imported before variants) into a variant. */
        assignCards: (id: string, vid: string, count?: number) =>
          c.post<{ moved: number }>(`/admin/products/${seg(id)}/cards/assign-variant`, { variant_id: vid, count }),
        /** Archives when orders/cards reference it, else deletes. */
        remove: (id: string, vid: string) =>
          c.delete<{ outcome: 'archived' | 'deleted' }>(`/admin/products/${seg(id)}/variants/${seg(vid)}`),
      },
    },
    orders: {
      list: (q: {
        status?: OrderStatus | ''
        q?: string
        page?: number
        page_size?: number
        /** NOT in contract (proposed): exact buyer filter for the inbox side panel. */
        buyer_id?: string
      }) => c.get<Paginated<AdminOrder>>('/admin/orders', q),
      get: (id: string) => c.get<AdminOrderDetail>(`/admin/orders/${seg(id)}`),
      changePrice: (id: string, b: PriceChange, confirm_open_payment = false) =>
        c.patch<Order>(`/admin/orders/${seg(id)}/price`, { ...b, confirm_open_payment }),
      deliver: (id: string, b: DeliveryInput & { after_sales?: AfterSalesPeriodInput }) =>
        c.post<Order>(`/admin/orders/${seg(id)}/deliver`, b),
      /** ADR-093: a new version of a delivery; the earlier ones are kept. */
      updateDelivery: (id: string, b: DeliveryInput) => c.put<Order>(`/admin/orders/${seg(id)}/delivery`, b),
      /** ADR-093: counted from the delivery. */
      setAfterSalesPeriod: (id: string, b: AfterSalesPeriodInput) => c.put<Order>(`/admin/orders/${seg(id)}/after-sales-period`, b),
      cancel: (id: string, reason: string) =>
        c.post<Order>(`/admin/orders/${seg(id)}/cancel`, { reason }),
    },
    conversations: {
      list: (q: { filter?: ConversationFilter; status?: 'open' | 'closed'; page?: number; page_size?: number }) =>
        c.get<Paginated<Conversation>>('/admin/conversations', q),
      messages: (id: string, q: MessageQuery = {}) =>
        c.get<Message[]>(`/admin/conversations/${seg(id)}/messages`, { ...q }),
      send: (id: string, b: SendMessageBody) =>
        c.post<Message>(`/admin/conversations/${seg(id)}/messages`, b),
      /** staff read marker (owner 2026-11-22): opening a chat clears its unread dot for good */
      read: (id: string, message_id: number) =>
        c.post<void>(`/admin/conversations/${seg(id)}/read`, { message_id }),
      pins: (id: string) => c.get<Message[]>(`/admin/conversations/${seg(id)}/pins`),
      /** this agent's own inbox pin (owner 2026-12-11): invisible to other agents and to the buyer */
      pin: (id: string, on: boolean) =>
        on
          ? c.put<Conversation>(`/admin/conversations/${seg(id)}/pin`)
          : c.delete<Conversation>(`/admin/conversations/${seg(id)}/pin`),
      typing: (id: string) => c.post<void>(`/admin/conversations/${seg(id)}/typing`),
      assign: (id: string, agent_id: string | null) =>
        c.post<Conversation>(`/admin/conversations/${seg(id)}/assign`, { agent_id }),
      close: (id: string) => c.post<Conversation>(`/admin/conversations/${seg(id)}/close`),
      sendQuote: (id: string, b: QuoteInput) =>
        c.post<QuoteCardPayload>(`/admin/conversations/${seg(id)}/quotes`, b),
    },
    quotes: {
      withdraw: (id: string) => c.post<QuoteCardPayload>(`/admin/quotes/${seg(id)}/withdraw`),
    },
    agent: {
      getStatus: () => c.get<AgentStatus>('/admin/agent/status'),
      setStatus: (status: AgentStatusValue, message?: string | null) =>
        c.put<AgentStatus>('/admin/agent/status', message ? { status, message } : { status }),
      list: () => c.get<AgentInfo[]>('/admin/agents'),
    },
    replyTemplates: {
      list: () => c.get<ReplyTemplate[]>('/admin/reply-templates'),
      create: (b: ReplyTemplateInput) => c.post<ReplyTemplate>('/admin/reply-templates', b),
      update: (id: string, b: ReplyTemplateInput) =>
        c.put<ReplyTemplate>(`/admin/reply-templates/${seg(id)}`, b),
      remove: (id: string) => c.delete<void>(`/admin/reply-templates/${seg(id)}`),
    },
    ledger: (q: { page?: number; page_size?: number }) => c.get<Paginated<LedgerRow>>('/admin/ledger', q),
    audit: (q: { page?: number; page_size?: number }) => c.get<Paginated<AuditRow>>('/admin/audit', q),
    streamUrl: () => c.url('/admin/stream'),
  }
}
export type AdminApi = ReturnType<typeof createAdminApi>

/** Payment gateway hosts the buyer may be sent to (besides same-origin, e.g. the demo `/mockpay`). */
export const PAY_HOSTS: readonly string[] = ['zpayz.cn']

function currentBase(): string {
  return globalThis.location?.href ?? 'http://localhost/'
}

/**
 * Only allow navigating to a pay_url that is same-origin, or https on an allowlisted
 * gateway host. Defends against `javascript:`/`data:` URLs and open redirects / plain-http
 * phishing if the API were ever compromised.
 */
export function safePayUrl(raw: string, base = currentBase(), hosts: readonly string[] = PAY_HOSTS): string | null {
  try {
    const u = new URL(raw, base)
    const origin = new URL(base).origin
    if ((u.protocol === 'https:' || u.protocol === 'http:') && u.origin === origin) return u.toString()
    if (u.protocol === 'https:' && hosts.includes(u.hostname)) return u.toString()
    return null
  } catch {
    return null
  }
}

/**
 * URL for user-generated assets (attachments, covers) used in `href`/`src`/previews.
 * Same-origin (any scheme the page itself uses) or https only — never `javascript:`, `data:`, `blob:` from the server.
 */
export function safeAssetUrl(raw: string | null | undefined, base = currentBase()): string | null {
  if (!raw) return null
  try {
    const u = new URL(raw, base)
    const origin = new URL(base).origin
    if ((u.protocol === 'https:' || u.protocol === 'http:') && u.origin === origin) return u.toString()
    if (u.protocol === 'https:') return u.toString()
    return null
  } catch {
    return null
  }
}

/**
 * Links from product data (redeem URLs): https anywhere, or a same-origin relative path.
 * Never `http:`, `javascript:`, `data:`, protocol-relative `//host` or backslash tricks.
 */
export function safeLinkUrl(raw: string | null | undefined, base = currentBase()): string | null {
  if (!raw) return null
  const s = raw.trim()
  if (!s || /[\u0000-\u001f\\]/.test(s)) return null
  try {
    if (s.startsWith('/')) {
      if (s.startsWith('//')) return null
      const u = new URL(s, base)
      return u.origin === new URL(base).origin ? u.toString() : null
    }
    const u = new URL(s)
    return u.protocol === 'https:' && !u.username && !u.password ? u.toString() : null
  } catch {
    return null
  }
}

/** Accepts `{secrets: string[]}` (orders/{id}/reveal) or `{cards:[{code}]}` (lookup/reveal). */
export function revealedCodes(r: { secrets?: unknown; cards?: unknown } | null | undefined): string[] {
  if (!r) return []
  if (Array.isArray(r.secrets)) return r.secrets.filter((x): x is string => typeof x === 'string')
  if (Array.isArray(r.cards))
    return r.cards
      .map((c) => (c && typeof c === 'object' ? (c as { code?: unknown }).code : null))
      .filter((x): x is string => typeof x === 'string')
  return []
}

/** The revealed accounts with the buyer's own changes (ADR-089); tolerant like `revealedCodes`. */
export function revealedCards(r: { secrets?: unknown; cards?: unknown } | null | undefined): RevealedCard[] {
  const cards = Array.isArray(r?.cards) ? (r.cards as Partial<RevealedCard>[]).filter((c) => typeof c?.code === 'string') : []
  if (!cards.length) return revealedCodes(r).map((code) => ({ id: '', code }))
  return cards.map((c) => {
    const e = c.edit
    const edit = e && typeof e === 'object' ? { fields: e.fields ?? {}, totp: e.totp ?? '', note: e.note ?? '', at: e.at ?? null } : null
    return { id: String(c.id ?? ''), code: c.code!, edit, edited: !!c.edited }
  })
}

/** Only allow internal redirects (`/x`, not `//evil` or `https://...`). */
export function safeRedirect(raw: unknown, fallback = '/'): string {
  if (typeof raw !== 'string') return fallback
  if (!raw.startsWith('/') || raw.startsWith('//') || raw.startsWith('/\\')) return fallback
  return raw
}
