//! A minimal DER reader for the few X.509 and PKCS#10 fields the worker
//! needs: the SubjectPublicKeyInfo of a CSR or certificate (device
//! fingerprints), a certificate's validity (renewal timing) and its subject
//! common name (identity checks). Signature and chain validation is never
//! done here; that is rustls/webpki's job (see `tls.rs`).
//!
//! Only definite lengths and single-byte tags are accepted, which is all
//! DER produces for these structures.

pub const SEQUENCE: u8 = 0x30;
pub const SET: u8 = 0x31;
pub const INTEGER: u8 = 0x02;
pub const OID: u8 = 0x06;
pub const UTC_TIME: u8 = 0x17;
pub const GENERALIZED_TIME: u8 = 0x18;
const CONTEXT_0: u8 = 0xa0;
/// 2.5.4.3 (id-at-commonName)
const OID_COMMON_NAME: &[u8] = &[0x55, 0x04, 0x03];

#[derive(Debug, Clone, Copy)]
pub struct Tlv<'a> {
    pub tag: u8,
    /// The value bytes.
    pub content: &'a [u8],
    /// Tag, length and value: the element's full DER encoding.
    pub raw: &'a [u8],
}

/// Read one element from the front of `input`. Returns it and the rest.
pub fn read(input: &[u8]) -> Result<(Tlv<'_>, &[u8]), String> {
    let (&tag, rest) = input.split_first().ok_or("DER: unexpected end of input")?;
    if tag & 0x1f == 0x1f {
        return Err("DER: multi-byte tags are not supported".into());
    }
    let (&first, rest) = rest.split_first().ok_or("DER: missing length")?;
    let (len, rest) = if first < 0x80 {
        (first as usize, rest)
    } else {
        let n = (first & 0x7f) as usize;
        if n == 0 || n > 4 || rest.len() < n {
            return Err("DER: unsupported or truncated length".into());
        }
        let mut len = 0usize;
        for &b in &rest[..n] {
            len = (len << 8) | b as usize;
        }
        if len < 0x80 || (n > 1 && rest[0] == 0) {
            return Err("DER: length is not minimally encoded".into());
        }
        (len, &rest[n..])
    };
    if rest.len() < len {
        return Err("DER: element is longer than its input".into());
    }
    let header = input.len() - rest.len();
    let tlv = Tlv { tag, content: &rest[..len], raw: &input[..header + len] };
    Ok((tlv, &rest[len..]))
}

/// Read one element and require its tag.
pub fn expect(input: &[u8], tag: u8) -> Result<(Tlv<'_>, &[u8]), String> {
    let (tlv, rest) = read(input)?;
    if tlv.tag != tag {
        return Err(format!("DER: expected tag {tag:#04x}, found {:#04x}", tlv.tag));
    }
    Ok((tlv, rest))
}

/// Read a whole input that must be exactly one element with `tag`.
fn only(input: &[u8], tag: u8) -> Result<Tlv<'_>, String> {
    let (tlv, rest) = expect(input, tag)?;
    if !rest.is_empty() {
        return Err("DER: trailing data".into());
    }
    Ok(tlv)
}

/// The SubjectPublicKeyInfo (full DER) of a PKCS#10 certification request.
pub fn csr_spki(csr: &[u8]) -> Result<&[u8], String> {
    let outer = only(csr, SEQUENCE)?;
    let (info, _) = expect(outer.content, SEQUENCE)?;
    let (_version, rest) = expect(info.content, INTEGER)?;
    let (_subject, rest) = expect(rest, SEQUENCE)?;
    let (spki, _) = expect(rest, SEQUENCE)?;
    Ok(spki.raw)
}

/// The subject Name (full DER) of a PKCS#10 certification request.
pub fn csr_subject(csr: &[u8]) -> Result<&[u8], String> {
    let outer = only(csr, SEQUENCE)?;
    let (info, _) = expect(outer.content, SEQUENCE)?;
    let (_version, rest) = expect(info.content, INTEGER)?;
    let (subject, _) = expect(rest, SEQUENCE)?;
    Ok(subject.raw)
}

/// The fields of a certificate's TBSCertificate the worker reads.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CertInfo<'a> {
    pub not_before: i64,
    pub not_after: i64,
    pub subject: &'a [u8],
    pub spki: &'a [u8],
}

pub fn cert_info(cert: &[u8]) -> Result<CertInfo<'_>, String> {
    let outer = only(cert, SEQUENCE)?;
    let (tbs, _) = expect(outer.content, SEQUENCE)?;
    let mut rest = tbs.content;
    let (first, after) = read(rest)?;
    if first.tag == CONTEXT_0 {
        rest = after; // explicit version
    }
    let (_serial, rest) = expect(rest, INTEGER)?;
    let (_sig, rest) = expect(rest, SEQUENCE)?;
    let (_issuer, rest) = expect(rest, SEQUENCE)?;
    let (validity, rest) = expect(rest, SEQUENCE)?;
    let (subject, rest) = expect(rest, SEQUENCE)?;
    let (spki, _) = expect(rest, SEQUENCE)?;
    let (nb, after) = read(validity.content)?;
    let (na, after) = read(after)?;
    if !after.is_empty() {
        return Err("DER: malformed validity".into());
    }
    Ok(CertInfo { not_before: parse_time(&nb)?, not_after: parse_time(&na)?, subject: subject.raw, spki: spki.raw })
}

fn digits(s: &[u8]) -> Result<u32, String> {
    if s.is_empty() || !s.iter().all(u8::is_ascii_digit) {
        return Err("DER: bad digits in time".into());
    }
    Ok(s.iter().fold(0u32, |acc, d| acc * 10 + (d - b'0') as u32))
}

/// UTCTime (YYMMDDHHMMSSZ) or GeneralizedTime (YYYYMMDDHHMMSSZ) as Unix seconds.
pub fn parse_time(t: &Tlv<'_>) -> Result<i64, String> {
    let s = t.content;
    let (year, rest) = match t.tag {
        UTC_TIME if s.len() == 13 => {
            let yy = digits(&s[..2])? as i32;
            (if yy < 50 { 2000 + yy } else { 1900 + yy }, &s[2..])
        }
        GENERALIZED_TIME if s.len() == 15 => (digits(&s[..4])? as i32, &s[4..]),
        _ => return Err("DER: unsupported time encoding".into()),
    };
    if rest[10] != b'Z' {
        return Err("DER: time must be in UTC (Z)".into());
    }
    let month = time::Month::try_from(digits(&rest[0..2])? as u8).map_err(|e| e.to_string())?;
    let date = time::Date::from_calendar_date(year, month, digits(&rest[2..4])? as u8).map_err(|e| e.to_string())?;
    let clock = time::Time::from_hms(digits(&rest[4..6])? as u8, digits(&rest[6..8])? as u8, digits(&rest[8..10])? as u8)
        .map_err(|e| e.to_string())?;
    Ok(time::PrimitiveDateTime::new(date, clock).assume_utc().unix_timestamp())
}

/// The single commonName of an X.501 Name. Errors when there is none or
/// more than one.
pub fn common_name(name: &[u8]) -> Result<String, String> {
    let seq = only(name, SEQUENCE)?;
    let mut found: Vec<String> = vec![];
    let mut rdns = seq.content;
    while !rdns.is_empty() {
        let (set, rest) = expect(rdns, SET)?;
        rdns = rest;
        let mut atvs = set.content;
        while !atvs.is_empty() {
            let (atv, rest) = expect(atvs, SEQUENCE)?;
            atvs = rest;
            let (oid, value) = expect(atv.content, OID)?;
            if oid.content == OID_COMMON_NAME {
                let (v, _) = read(value)?;
                // UTF8String, PrintableString, IA5String
                if !matches!(v.tag, 0x0c | 0x13 | 0x16) {
                    return Err("DER: unsupported commonName string type".into());
                }
                found.push(String::from_utf8(v.content.to_vec()).map_err(|_| "DER: commonName is not UTF-8")?);
            }
        }
    }
    match found.len() {
        1 => Ok(found.remove(0)),
        0 => Err("the name has no commonName".into()),
        _ => Err("the name has more than one commonName".into()),
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn lengths_and_tags() {
        let (t, rest) = read(&[0x04, 0x02, 0xaa, 0xbb, 0xff]).unwrap();
        assert_eq!((t.tag, t.content, t.raw, rest), (0x04, &[0xaa, 0xbb][..], &[0x04, 0x02, 0xaa, 0xbb][..], &[0xff][..]));
        let mut long = vec![0x04, 0x81, 0x80];
        long.extend(std::iter::repeat_n(0u8, 0x80));
        assert_eq!(read(&long).unwrap().0.content.len(), 0x80);
        assert!(read(&[0x04, 0x81, 0x05, 0, 0, 0, 0, 0]).is_err(), "non-minimal long form");
        assert!(read(&[0x04, 0x80]).is_err(), "indefinite length");
        assert!(read(&[0x04, 0x05, 0x00]).is_err(), "truncated");
        assert!(read(&[0x1f, 0x01, 0x00]).is_err(), "high tag");
        assert!(read(&[]).is_err());
    }

    #[test]
    fn times() {
        let utc = Tlv { tag: UTC_TIME, content: b"261219080000Z", raw: &[] };
        assert_eq!(parse_time(&utc).unwrap(), crate::util::parse_time("2026-12-19T08:00:00Z").unwrap());
        let gen = Tlv { tag: GENERALIZED_TIME, content: b"20500101000000Z", raw: &[] };
        assert_eq!(parse_time(&gen).unwrap(), crate::util::parse_time("2050-01-01T00:00:00Z").unwrap());
        let old = Tlv { tag: UTC_TIME, content: b"991231235959Z", raw: &[] };
        assert_eq!(parse_time(&old).unwrap(), crate::util::parse_time("1999-12-31T23:59:59Z").unwrap());
        for bad in [&b"2612190800Z"[..], b"261319080000Z", b"261219080000+"] {
            assert!(parse_time(&Tlv { tag: UTC_TIME, content: bad, raw: &[] }).is_err());
        }
    }
}
