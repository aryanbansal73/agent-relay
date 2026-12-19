//! TLS client configurations for the worker listener (docs/pairing-protocol.md).
//!
//! Both configurations speak TLS 1.3 only, offer ALPN `http/1.1` and verify
//! the server as `relay-hub`, whatever host the URL names:
//!
//! - **Enrollment** ([`enrollment_config`]): no client certificate. The
//!   server must present its chain including the hub CA certificate. A CA
//!   certificate in that chain whose SHA-256 equals the pinned hub
//!   fingerprint becomes the only trust anchor, and the end-entity
//!   certificate is then verified against it by rustls's WebPKI verifier
//!   (signature, validity, server-auth usage, name `relay-hub`).
//! - **Mutual TLS** ([`mtls_config`]): the device certificate and key, and
//!   the stored hub CA as the only trust anchor.

use rustls::client::danger::{HandshakeSignatureValid, ServerCertVerified, ServerCertVerifier};
use rustls::client::WebPkiServerVerifier;
use rustls::crypto::CryptoProvider;
use rustls::pki_types::{CertificateDer, PrivateKeyDer, ServerName, UnixTime};
use rustls::{CertificateError, ClientConfig, DigitallySignedStruct, Error, RootCertStore, SignatureScheme};
use std::sync::Arc;

/// The name every hub server certificate carries and the worker verifies.
pub const HUB_SERVER_NAME: &str = "relay-hub";

/// The ring provider, the only one the worker builds with. rustls 0.23.48
/// deprecated it for lacking post-quantum key exchange; the hub listener is
/// Python `ssl` with P-256/X25519, which ring covers.
#[allow(deprecated)]
pub fn provider() -> Arc<CryptoProvider> {
    Arc::new(rustls::crypto::ring::default_provider())
}

fn hub_name() -> ServerName<'static> {
    ServerName::try_from(HUB_SERVER_NAME).expect("static DNS name")
}

pub fn sha256(data: &[u8]) -> [u8; 32] {
    use sha2::Digest;
    sha2::Sha256::digest(data).into()
}

/// `sha256:<hex>` as the protocol writes fingerprints.
pub fn fingerprint(data: &[u8]) -> String {
    crate::util::sha256_digest(data)
}

/// Parse `sha256:<64 hex>` (hex in either case).
pub fn parse_fingerprint(text: &str) -> Result<[u8; 32], String> {
    let hex = text.trim().strip_prefix("sha256:").ok_or("a fingerprint must start with sha256:")?;
    if hex.len() != 64 || !hex.bytes().all(|b| b.is_ascii_hexdigit()) {
        return Err("a fingerprint must be sha256: followed by 64 hex digits".into());
    }
    let mut out = [0u8; 32];
    for (i, chunk) in hex.as_bytes().chunks(2).enumerate() {
        out[i] = u8::from_str_radix(std::str::from_utf8(chunk).unwrap_or("zz"), 16).map_err(|e| e.to_string())?;
    }
    Ok(out)
}

/// Verifies the hub against a CA whose fingerprint is pinned (enrollment).
#[derive(Debug)]
pub struct PinnedCaVerifier {
    pin: [u8; 32],
    provider: Arc<CryptoProvider>,
}

impl PinnedCaVerifier {
    pub fn new(pin: [u8; 32]) -> Self {
        Self { pin, provider: provider() }
    }
}

impl ServerCertVerifier for PinnedCaVerifier {
    fn verify_server_cert(
        &self,
        end_entity: &CertificateDer<'_>,
        intermediates: &[CertificateDer<'_>],
        _server_name: &ServerName<'_>,
        ocsp_response: &[u8],
        now: UnixTime,
    ) -> Result<ServerCertVerified, Error> {
        if sha256(end_entity) == self.pin {
            // The CA itself is never a server certificate.
            return Err(Error::InvalidCertificate(CertificateError::Other(rustls::OtherError(Arc::new(
                SimpleError("the hub presented its CA certificate as its server certificate"),
            )))));
        }
        let ca = intermediates
            .iter()
            .find(|c| sha256(c) == self.pin)
            .ok_or(Error::InvalidCertificate(CertificateError::UnknownIssuer))?;
        let mut roots = RootCertStore::empty();
        roots.add(ca.clone().into_owned()).map_err(|_| Error::InvalidCertificate(CertificateError::BadEncoding))?;
        let inner = WebPkiServerVerifier::builder_with_provider(Arc::new(roots), self.provider.clone())
            .build()
            .map_err(|e| Error::General(format!("cannot build the pinned verifier: {e}")))?;
        inner.verify_server_cert(end_entity, &[], &hub_name(), ocsp_response, now)
    }

    fn verify_tls12_signature(&self, message: &[u8], cert: &CertificateDer<'_>, dss: &DigitallySignedStruct)
        -> Result<HandshakeSignatureValid, Error> {
        rustls::crypto::verify_tls12_signature(message, cert, dss, &self.provider.signature_verification_algorithms)
    }

    fn verify_tls13_signature(&self, message: &[u8], cert: &CertificateDer<'_>, dss: &DigitallySignedStruct)
        -> Result<HandshakeSignatureValid, Error> {
        rustls::crypto::verify_tls13_signature(message, cert, dss, &self.provider.signature_verification_algorithms)
    }

    fn supported_verify_schemes(&self) -> Vec<SignatureScheme> {
        self.provider.signature_verification_algorithms.supported_schemes()
    }
}

/// Verifies the hub against the stored CA with the name `relay-hub`,
/// whatever host the URL names (mutual TLS after enrollment).
#[derive(Debug)]
pub struct HubCaVerifier {
    inner: Arc<WebPkiServerVerifier>,
}

impl HubCaVerifier {
    pub fn new(ca: &CertificateDer<'_>) -> Result<Self, String> {
        let mut roots = RootCertStore::empty();
        roots.add(ca.clone().into_owned()).map_err(|e| format!("the stored hub CA is unusable: {e}"))?;
        let inner = WebPkiServerVerifier::builder_with_provider(Arc::new(roots), provider())
            .build()
            .map_err(|e| format!("cannot build the hub verifier: {e}"))?;
        Ok(Self { inner })
    }
}

impl ServerCertVerifier for HubCaVerifier {
    fn verify_server_cert(
        &self,
        end_entity: &CertificateDer<'_>,
        intermediates: &[CertificateDer<'_>],
        _server_name: &ServerName<'_>,
        ocsp_response: &[u8],
        now: UnixTime,
    ) -> Result<ServerCertVerified, Error> {
        self.inner.verify_server_cert(end_entity, intermediates, &hub_name(), ocsp_response, now)
    }

    fn verify_tls12_signature(&self, message: &[u8], cert: &CertificateDer<'_>, dss: &DigitallySignedStruct)
        -> Result<HandshakeSignatureValid, Error> {
        self.inner.verify_tls12_signature(message, cert, dss)
    }

    fn verify_tls13_signature(&self, message: &[u8], cert: &CertificateDer<'_>, dss: &DigitallySignedStruct)
        -> Result<HandshakeSignatureValid, Error> {
        self.inner.verify_tls13_signature(message, cert, dss)
    }

    fn supported_verify_schemes(&self) -> Vec<SignatureScheme> {
        self.inner.supported_verify_schemes()
    }
}

#[derive(Debug)]
struct SimpleError(&'static str);

impl std::fmt::Display for SimpleError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(self.0)
    }
}

impl std::error::Error for SimpleError {}

fn tls13_builder() -> Result<rustls::ConfigBuilder<ClientConfig, rustls::WantsVerifier>, String> {
    ClientConfig::builder_with_provider(provider())
        .with_protocol_versions(&[&rustls::version::TLS13])
        .map_err(|e| format!("TLS 1.3 unavailable: {e}"))
}

/// Server-authenticated TLS to a hub whose CA fingerprint is pinned.
pub fn enrollment_config(pin: [u8; 32]) -> Result<ClientConfig, String> {
    let mut config = tls13_builder()?
        .dangerous()
        .with_custom_certificate_verifier(Arc::new(PinnedCaVerifier::new(pin)))
        .with_no_client_auth();
    config.alpn_protocols = vec![b"http/1.1".to_vec()];
    Ok(config)
}

/// Mutual TLS with the device certificate, trusting only the stored hub CA.
pub fn mtls_config(ca: &CertificateDer<'_>, chain: Vec<CertificateDer<'static>>, key: PrivateKeyDer<'static>)
    -> Result<ClientConfig, String> {
    let mut config = tls13_builder()?
        .dangerous()
        .with_custom_certificate_verifier(Arc::new(HubCaVerifier::new(ca)?))
        .with_client_auth_cert(chain, key)
        .map_err(|e| format!("the device certificate or key is unusable: {e}"))?;
    config.alpn_protocols = vec![b"http/1.1".to_vec()];
    Ok(config)
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;
    use crate::testpki::{Pki, ServerOpts};

    fn now() -> UnixTime {
        UnixTime::now()
    }

    fn verify(pin: [u8; 32], chain: &[CertificateDer<'static>]) -> Result<ServerCertVerified, Error> {
        let name = ServerName::try_from("127.0.0.1").unwrap();
        PinnedCaVerifier::new(pin).verify_server_cert(&chain[0], &chain[1..], &name, &[], now())
    }

    #[test]
    fn fingerprints_parse_strictly() {
        let hex = "ab".repeat(32);
        assert_eq!(parse_fingerprint(&format!("sha256:{hex}")).unwrap(), [0xab; 32]);
        assert_eq!(parse_fingerprint(&format!("sha256:{}", hex.to_uppercase())).unwrap(), [0xab; 32]);
        for bad in [hex.clone(), format!("sha1:{hex}"), format!("sha256:{}", &hex[..62]), format!("sha256:{}zz", &hex[..62])] {
            assert!(parse_fingerprint(&bad).is_err(), "{bad}");
        }
    }

    #[test]
    fn pinned_verifier_accepts_only_the_pinned_ca_and_name() {
        let pki = Pki::new();
        let pin = sha256(&pki.ca_der);

        // Pin match: server chain [leaf, CA].
        let good = pki.server(ServerOpts::default());
        verify(pin, &good.chain).expect("pinned CA and relay-hub name");

        // Pin mismatch.
        let mut other = pin;
        other[0] ^= 1;
        assert!(matches!(verify(other, &good.chain), Err(Error::InvalidCertificate(CertificateError::UnknownIssuer))));

        // The server leaves the CA out of its chain: nothing to pin against.
        assert!(verify(pin, &good.chain[..1]).is_err());

        // Wrong CA: a second CA signs the leaf, and the server presents the
        // pinned CA next to it anyway.
        let rogue = Pki::new();
        let forged = rogue.server(ServerOpts::default());
        let chain = vec![forged.chain[0].clone(), pki.ca_der.clone()];
        assert!(verify(pin, &chain).is_err(), "a leaf from another CA must not verify");
        // ...or presents its own CA, which is not pinned.
        assert!(verify(pin, &forged.chain).is_err());

        // Wrong server name: the leaf is for another name.
        let misnamed = pki.server(ServerOpts { dns: "not-the-hub".into(), ..Default::default() });
        assert!(matches!(
            verify(pin, &misnamed.chain),
            Err(Error::InvalidCertificate(CertificateError::NotValidForName | CertificateError::NotValidForNameContext { .. }))
        ));

        // Self-signed server certificate.
        let selfsigned = Pki::self_signed_server();
        assert!(verify(pin, &selfsigned).is_err());
        assert!(verify(sha256(&selfsigned[0]), &selfsigned).is_err(), "pinning the leaf itself is not enough");

        // The CA presented as the server certificate.
        assert!(verify(pin, &[pki.ca_der.clone(), pki.ca_der.clone()]).is_err());
    }

    #[test]
    fn hub_ca_verifier_ignores_the_url_host_and_checks_relay_hub() {
        let pki = Pki::new();
        let v = HubCaVerifier::new(&pki.ca_der).unwrap();
        let good = pki.server(ServerOpts::default());
        let ip = ServerName::try_from("10.1.2.3").unwrap();
        v.verify_server_cert(&good.chain[0], &[], &ip, &[], now()).expect("relay-hub leaf");
        let misnamed = pki.server(ServerOpts { dns: "other".into(), ..Default::default() });
        assert!(v.verify_server_cert(&misnamed.chain[0], &[], &ip, &[], now()).is_err());
        let rogue = Pki::new().server(ServerOpts::default());
        assert!(v.verify_server_cert(&rogue.chain[0], &[], &ip, &[], now()).is_err());
    }

    #[test]
    fn configs_are_tls13_only_with_http11_alpn() {
        let pki = Pki::new();
        let c = enrollment_config(sha256(&pki.ca_der)).unwrap();
        assert_eq!(c.alpn_protocols, vec![b"http/1.1".to_vec()]);
        let dev = pki.device("desktop-a", None);
        let c = mtls_config(&pki.ca_der, vec![dev.cert_der.clone()], dev.key()).unwrap();
        assert!(c.client_auth_cert_resolver.has_certs());
    }
}
