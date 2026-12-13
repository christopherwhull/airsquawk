/**
 * Helpers for reading FAA SWIM FDPS messages received with solclientjs.
 * Shared by tools/fdps-relay.js and tools/fdps-harness.js.
 */

const zlib = require('zlib');

// The Solace client returns binary attachments as a Uint8Array (version10_5 profile) or as a
// latin1 string with one character per byte (older profiles).
function toBuffer(value) {
    if (value === null || value === undefined) return null;
    if (Buffer.isBuffer(value)) return value;
    if (typeof value === 'string') return Buffer.from(value, 'latin1');
    if (value instanceof Uint8Array) return Buffer.from(value.buffer, value.byteOffset, value.byteLength);
    if (value instanceof ArrayBuffer) return Buffer.from(value);
    return null;
}

/**
 * Extracts the payload text from a Solace message.
 * kind is 'text' (JMS TextMessage, carried as an SDT string), 'xml' (Solace XML content part,
 * which is how FDPS delivers), 'binary' (bytes, such as a JMS BytesMessage; gzip is detected and
 * expanded) or 'empty'. bytes is the size as received, before any decompression.
 */
function decodePayload(message, messageTypes) {
    let type = null;
    try { type = message.getType(); } catch (_) { /* not available */ }

    if (messageTypes && type === messageTypes.TEXT) {
        try {
            const container = message.getSdtContainer();
            const value = container ? container.getValue() : null;
            if (typeof value === 'string') {
                return { text: value, kind: 'text', compressed: false, bytes: Buffer.byteLength(value) };
            }
        } catch (_) { /* fall through to the other payload parts */ }
    }

    try {
        const xml = message.getXmlContent ? message.getXmlContent() : null;
        if (xml) {
            const text = String(xml);
            return { text, kind: 'xml', compressed: false, bytes: Buffer.byteLength(text) };
        }
    } catch (_) { /* fall through */ }

    let buffer = null;
    try { buffer = toBuffer(message.getBinaryAttachment()); } catch (_) { /* no attachment */ }
    if (!buffer || buffer.length === 0) return { text: '', kind: 'empty', compressed: false, bytes: 0 };

    const bytes = buffer.length;
    if (buffer[0] === 0x1f && buffer[1] === 0x8b) {
        try {
            return { text: zlib.gunzipSync(buffer).toString('utf8'), kind: 'binary', compressed: true, bytes };
        } catch (error) {
            return { text: '', kind: 'binary', compressed: true, bytes, error: `gunzip failed: ${error.message}` };
        }
    }
    return { text: buffer.toString('utf8'), kind: 'binary', compressed: false, bytes };
}

function userProperties(message) {
    let map = null;
    try { map = message.getUserPropertyMap(); } catch (_) { return {}; }
    if (!map || typeof map.getKeys !== 'function') return {};
    const properties = {};
    for (const key of map.getKeys()) {
        try {
            const field = map.getField(key);
            const value = field ? field.getValue() : null;
            properties[key] = value === null || value === undefined || typeof value !== 'object' ? value : String(value);
        } catch (_) {
            properties[key] = null;
        }
    }
    return properties;
}

function destinationName(message) {
    try {
        const destination = message.getDestination();
        return destination ? destination.getName() : null;
    } catch (_) {
        return null;
    }
}

// Service, message type and source facility from the FDPS_* message properties. The topic
// (FDPS/<service>/<message type>/<freq>/<recon>/<facility>/...) is the fallback.
function messageLabels(properties, destination) {
    const topic = destination ? destination.split('/') : [];
    return {
        service: properties.FDPS_DataType || topic[1] || null,
        messageType: properties.FDPS_MessageType || topic[2] || null,
        facility: properties.FDPS_SourceFacility || topic[5] || null,
    };
}

module.exports = { toBuffer, decodePayload, userProperties, destinationName, messageLabels };
