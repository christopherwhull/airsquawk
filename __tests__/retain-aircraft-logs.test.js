const { S3Client, ListObjectsV2Command, DeleteObjectCommand } = require('@aws-sdk/client-s3');
const { findExpiredLogs, deleteExpiredLogs } = require('../tools/retain-aircraft-logs');

const now = Date.parse('2026-12-12T12:00:00Z');
const old = { Key: 'data/piaware_aircraft_log_20261111_1159.json', LastModified: new Date('2026-11-11T11:59:00Z'), ETag: '"old"', Size: 100 };

test('paginates and selects only valid minute logs older than the cutoff by key and modification time', async () => {
    const send = jest.fn()
        .mockResolvedValueOnce({
            Contents: [
                old,
                { ...old, Key: 'data/piaware_aircraft_log_20261111_1200.json' },
                { ...old, LastModified: new Date('2026-12-01T00:00:00Z') },
                { ...old, Key: 'data/piaware_aircraft_log_20260230_1200.json' },
                { ...old, Key: 'data/hourly/positions_20260101_0000.json' },
            ],
            IsTruncated: true,
            NextContinuationToken: 'next',
        })
        .mockResolvedValueOnce({ Contents: [{ ...old, Key: 'data/piaware_aircraft_log_20261110_0000.json' }] });
    const result = await findExpiredLogs({ send }, 'live', now);
    expect(result.map(item => item.Key)).toEqual([old.Key, 'data/piaware_aircraft_log_20261110_0000.json']);
    expect(send.mock.calls[0][0]).toBeInstanceOf(ListObjectsV2Command);
    expect(send.mock.calls[1][0].input.ContinuationToken).toBe('next');
});

test('rejects incomplete pagination rather than using a partial listing', async () => {
    const send = jest.fn().mockResolvedValue({ IsTruncated: true });
    await expect(findExpiredLogs({ send }, 'live', now)).rejects.toThrow('truncated listing');
});

test('requires ETags before deletion and deletes with conditional requests', async () => {
    const send = jest.fn().mockResolvedValue({});
    await expect(deleteExpiredLogs({ send }, 'live', [old, { ...old, ETag: undefined }])).rejects.toThrow('no ETag');
    expect(send).not.toHaveBeenCalled();
    await expect(deleteExpiredLogs({ send }, 'live', [old])).resolves.toBe(1);
    expect(send.mock.calls[0][0]).toBeInstanceOf(DeleteObjectCommand);
    expect(send.mock.calls[0][0].input).toEqual({ Bucket: 'live', Key: old.Key, IfMatch: old.ETag });
});

test('reports partial deletion failures', async () => {
    const send = jest.fn().mockResolvedValueOnce({}).mockRejectedValueOnce(new Error('precondition failed'));
    await expect(deleteExpiredLogs({ send }, 'live', [old, old])).rejects.toThrow('stopped after 1 objects');
});

test('sends the ETag as an If-Match header', async () => {
    const handle = jest.fn().mockResolvedValue({ response: { statusCode: 204, headers: {}, body: '' } });
    const s3 = new S3Client({
        endpoint: 'http://localhost:9000',
        region: 'us-east-1',
        credentials: { accessKeyId: 'test', secretAccessKey: 'test' },
        forcePathStyle: true,
        requestHandler: { handle },
    });
    try {
        await deleteExpiredLogs(s3, 'live', [old]);
        expect(handle.mock.calls[0][0].headers['if-match']).toBe(old.ETag);
    } finally {
        s3.destroy();
    }
});
