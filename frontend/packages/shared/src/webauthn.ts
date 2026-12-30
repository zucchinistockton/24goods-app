/**
 * Passkeys (WebAuthn) for the staff console (ADR-084). The server sends and receives JSON with
 * base64url texts; the browser API wants bytes. Nothing secret passes through here: the private key
 * never leaves the device.
 */
type Json = Record<string, unknown>

export const toB64url = (buf: ArrayBuffer): string =>
  btoa(String.fromCharCode(...new Uint8Array(buf))).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '')

export function fromB64url(s: string): ArrayBuffer {
  const raw = atob(s.replace(/-/g, '+').replace(/_/g, '/'))
  return Uint8Array.from(raw, (c) => c.charCodeAt(0)).buffer
}

export const passkeysSupported = (): boolean =>
  typeof window !== 'undefined' && window.isSecureContext && 'PublicKeyCredential' in window

/** The person closed the system dialog, it timed out, or the device already holds a passkey. */
export const passkeyCancelled = (e: unknown): boolean =>
  e instanceof DOMException && ['NotAllowedError', 'AbortError', 'InvalidStateError'].includes(e.name)

const ids = (list: unknown) =>
  ((list as Json[] | undefined) ?? []).map((c) => ({
    type: 'public-key' as const,
    id: fromB64url(c.id as string),
    // usb, nfc, internal: the browser then asks for the right device
    ...(c.transports ? { transports: c.transports as AuthenticatorTransport[] } : {}),
  }))

export async function createPasskey(o: Json): Promise<Json> {
  const user = o.user as Json
  const cred = (await navigator.credentials.create({
    publicKey: {
      ...(o as unknown as PublicKeyCredentialCreationOptions),
      challenge: fromB64url(o.challenge as string),
      user: { ...(user as unknown as PublicKeyCredentialUserEntity), id: fromB64url(user.id as string) },
      excludeCredentials: ids(o.excludeCredentials),
    },
  })) as PublicKeyCredential
  const r = cred.response as AuthenticatorAttestationResponse
  return {
    id: cred.id,
    rawId: toB64url(cred.rawId),
    type: cred.type,
    response: {
      clientDataJSON: toB64url(r.clientDataJSON),
      attestationObject: toB64url(r.attestationObject),
      transports: r.getTransports?.() ?? [],
    },
  }
}

export async function usePasskey(o: Json): Promise<Json> {
  const cred = (await navigator.credentials.get({
    publicKey: {
      ...(o as unknown as PublicKeyCredentialRequestOptions),
      challenge: fromB64url(o.challenge as string),
      allowCredentials: ids(o.allowCredentials),
    },
  })) as PublicKeyCredential
  const r = cred.response as AuthenticatorAssertionResponse
  return {
    id: cred.id,
    rawId: toB64url(cred.rawId),
    type: cred.type,
    response: {
      clientDataJSON: toB64url(r.clientDataJSON),
      authenticatorData: toB64url(r.authenticatorData),
      signature: toB64url(r.signature),
    },
  }
}
