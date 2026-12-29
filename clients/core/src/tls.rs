//! 服务器使用自签名证书，客户端只接受登录时记录的那一张。

use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};

use rustls::client::danger::{HandshakeSignatureValid, ServerCertVerified, ServerCertVerifier};
use rustls::crypto::CryptoProvider;
use rustls::pki_types::{CertificateDer, ServerName, UnixTime};
use rustls::{ClientConfig, DigitallySignedStruct, SignatureScheme};
use sha2::{Digest, Sha256};

use crate::server::to_hex;

#[derive(Debug, Default)]
pub struct Seen {
    fingerprint: Mutex<Option<String>>,
    mismatch: AtomicBool,
}

impl Seen {
    pub fn fingerprint(&self) -> Option<String> {
        self.fingerprint.lock().unwrap().clone()
    }
    pub fn mismatch(&self) -> bool {
        self.mismatch.load(Ordering::Relaxed)
    }
}

pub fn config(pin: Option<&str>) -> (ClientConfig, Arc<Seen>) {
    #[allow(deprecated)]
    let provider = Arc::new(rustls::crypto::ring::default_provider());
    let seen = Arc::new(Seen::default());
    let verifier = Pinned {
        pin: pin.map(String::from),
        provider: provider.clone(),
        seen: seen.clone(),
    };
    let config = ClientConfig::builder_with_provider(provider)
        .with_safe_default_protocol_versions()
        .expect("ring supports the default TLS versions")
        .dangerous()
        .with_custom_certificate_verifier(Arc::new(verifier))
        .with_no_client_auth();
    (config, seen)
}

#[derive(Debug)]
struct Pinned {
    /// None 表示接受任意证书，由登录过程验证。
    pin: Option<String>,
    provider: Arc<CryptoProvider>,
    seen: Arc<Seen>,
}

impl ServerCertVerifier for Pinned {
    fn verify_server_cert(
        &self,
        cert: &CertificateDer<'_>,
        _: &[CertificateDer<'_>],
        _: &ServerName<'_>,
        _: &[u8],
        _: UnixTime,
    ) -> Result<ServerCertVerified, rustls::Error> {
        let fingerprint = to_hex(&Sha256::digest(cert.as_ref()));
        let expected = self.pin.as_ref().is_none_or(|pin| *pin == fingerprint);
        *self.seen.fingerprint.lock().unwrap() = Some(fingerprint);
        if expected {
            return Ok(ServerCertVerified::assertion());
        }
        self.seen.mismatch.store(true, Ordering::Relaxed);
        Err(rustls::Error::General(
            "not the certificate of the login".into(),
        ))
    }

    // 签名仍需验证，以确认服务器持有证书私钥。
    fn verify_tls12_signature(
        &self,
        message: &[u8],
        cert: &CertificateDer<'_>,
        dss: &DigitallySignedStruct,
    ) -> Result<HandshakeSignatureValid, rustls::Error> {
        rustls::crypto::verify_tls12_signature(
            message,
            cert,
            dss,
            &self.provider.signature_verification_algorithms,
        )
    }

    fn verify_tls13_signature(
        &self,
        message: &[u8],
        cert: &CertificateDer<'_>,
        dss: &DigitallySignedStruct,
    ) -> Result<HandshakeSignatureValid, rustls::Error> {
        rustls::crypto::verify_tls13_signature(
            message,
            cert,
            dss,
            &self.provider.signature_verification_algorithms,
        )
    }

    fn supported_verify_schemes(&self) -> Vec<SignatureScheme> {
        self.provider
            .signature_verification_algorithms
            .supported_schemes()
    }
}
