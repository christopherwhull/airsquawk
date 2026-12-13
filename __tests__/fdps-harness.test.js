const fs = require('fs');
const os = require('os');
const path = require('path');
const zlib = require('zlib');
const { parseArgs, classify, RecordWriter } = require('../tools/fdps-harness');
const { decodePayload, messageLabels } = require('../lib/fdps-message');

// Same values as solace.MessageType.
const TYPES = { BINARY: 0, MAP: 1, STREAM: 2, TEXT: 3 };

function fakeMessage({ type = TYPES.BINARY, text = null, xml = null, binary = null } = {}) {
    return {
        getType: () => type,
        getSdtContainer: () => (text === null ? null : { getValue: () => text }),
        getXmlContent: () => xml,
        getBinaryAttachment: () => binary,
    };
}

// decodePayload and messageLabels live in lib/fdps-message.js and are shared with the relay.
describe('fdps harness', () => {
    describe('parseArgs', () => {
        test('uses defaults with no options', () => {
            expect(parseArgs([])).toMatchObject({ duration: 0, max: 0, save: 'sample', samplePerType: 25, statsEvery: 10 });
        });

        test('reads options', () => {
            expect(parseArgs(['--duration', '60', '--max', '500', '--save', 'all', '--rotate-mb', '5', '--verbose']))
                .toMatchObject({ duration: 60, max: 500, save: 'all', rotateMb: 5, verbose: true });
        });

        test('rejects bad values and unknown options', () => {
            expect(() => parseArgs(['--save', 'some'])).toThrow(/--save/);
            expect(() => parseArgs(['--duration', '-1'])).toThrow(/--duration/);
            expect(() => parseArgs(['--max'])).toThrow(/--max/);
            expect(() => parseArgs(['--rotate-mb', '0'])).toThrow(/--rotate-mb/);
            expect(() => parseArgs(['--bogus'])).toThrow(/Unknown option/);
        });
    });

    describe('decodePayload', () => {
        test('reads a JMS text message from the SDT container', () => {
            const message = fakeMessage({ type: TYPES.TEXT, text: '<a/>' });
            expect(decodePayload(message, TYPES)).toMatchObject({ text: '<a/>', kind: 'text', compressed: false });
        });

        test('expands a gzip binary payload', () => {
            const gz = zlib.gzipSync('<ns:MessageCollection/>');
            const result = decodePayload(fakeMessage({ binary: new Uint8Array(gz) }), TYPES);
            expect(result).toMatchObject({ text: '<ns:MessageCollection/>', kind: 'binary', compressed: true, bytes: gz.length });
        });

        test('accepts latin1 strings from older client profiles', () => {
            const latin1 = Buffer.from('<b>Zürich</b>', 'utf8').toString('latin1');
            expect(decodePayload(fakeMessage({ binary: latin1 }), TYPES).text).toBe('<b>Zürich</b>');
        });

        test('reports a broken gzip payload instead of throwing', () => {
            const result = decodePayload(fakeMessage({ binary: Buffer.from([0x1f, 0x8b, 0x00, 0x01]) }), TYPES);
            expect(result.compressed).toBe(true);
            expect(result.error).toMatch(/gunzip failed/);
        });

        test('returns empty when there is no payload', () => {
            expect(decodePayload(fakeMessage(), TYPES)).toMatchObject({ text: '', kind: 'empty', bytes: 0 });
        });
    });

    describe('classify', () => {
        test('finds the root element after the declaration and comments, without its prefix', () => {
            const xml = '<?xml version="1.0"?>\n<!-- <nope/> -->\n<ns5:MessageCollection xmlns:ns5="x"><message/></ns5:MessageCollection>';
            expect(classify(xml)).toBe('MessageCollection');
        });

        test('labels payloads that are not XML', () => {
            expect(classify('')).toBe('(empty)');
            expect(classify('{"a":1}')).toBe('(json)');
            expect(classify('hello')).toBe('(text)');
        });
    });

    describe('messageLabels', () => {
        test('prefers the FDPS message properties', () => {
            const properties = { FDPS_DataType: 'FlightFIXM', FDPS_MessageType: 'HP_FIXM', FDPS_SourceFacility: 'ZHU' };
            expect(messageLabels(properties, 'FDPS/X/Y/false/FDPS_Recon/ZZZ')).toEqual({
                service: 'FlightFIXM', messageType: 'HP_FIXM', facility: 'ZHU',
            });
        });

        test('falls back to the topic segments', () => {
            const topic = 'FDPS/STATUS/status/FDPS_OneMinFreq/FDPS_Recon/ZLA/FDPS_Authoritative';
            expect(messageLabels({}, topic)).toEqual({ service: 'STATUS', messageType: 'status', facility: 'ZLA' });
            expect(messageLabels({}, null)).toEqual({ service: null, messageType: null, facility: null });
        });
    });

    describe('RecordWriter', () => {
        let dir;
        beforeEach(() => { dir = fs.mkdtempSync(path.join(os.tmpdir(), 'fdps-harness-')); });
        afterEach(() => { fs.rmSync(dir, { recursive: true, force: true }); });

        const lines = file => fs.readFileSync(path.join(dir, file), 'utf8').trim().split('\n');

        test('sample mode keeps a limited number of records per root element', async () => {
            const writer = new RecordWriter({ dir, mode: 'sample', samplePerType: 2, rotateBytes: 1e6 });
            for (let i = 0; i < 3; i++) writer.write('A', { i });
            writer.write('B', { i: 0 });
            await writer.close();
            expect(writer.files).toEqual(['samples.ndjson']);
            expect(lines('samples.ndjson')).toHaveLength(3);
        });

        test('all mode rotates files at the size limit', async () => {
            const writer = new RecordWriter({ dir, mode: 'all', samplePerType: 0, rotateBytes: 50 });
            for (let i = 0; i < 3; i++) writer.write('A', { payload: 'x'.repeat(30), i });
            await writer.close();
            expect(writer.files).toEqual(['messages-001.ndjson', 'messages-002.ndjson', 'messages-003.ndjson']);
            expect(writer.records).toBe(3);
        });

        test('none mode writes nothing', async () => {
            const writer = new RecordWriter({ dir, mode: 'none', samplePerType: 25, rotateBytes: 1e6 });
            expect(writer.write('A', { i: 0 })).toBe(false);
            await writer.close();
            expect(fs.readdirSync(dir)).toEqual([]);
        });
    });
});
