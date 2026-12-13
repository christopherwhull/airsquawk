#!/usr/bin/env node

const { S3Client, ListObjectsV2Command, DeleteObjectCommand } = require('@aws-sdk/client-s3');

const PREFIX = 'data/piaware_aircraft_log_';
const RETENTION_DAYS = 31;
const DAY_MS = 24 * 60 * 60 * 1000;

function isExpiredLog(object, cutoff) {
    const match = /^data\/piaware_aircraft_log_(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})\.json$/.exec(object.Key || '');
    if (!match || !object.LastModified) return false;

    const [, year, month, day, hour, minute] = match;
    const timestamp = `${year}-${month}-${day}T${hour}:${minute}:00.000Z`;
    const logTime = new Date(timestamp);
    const modifiedTime = new Date(object.LastModified);
    return Number.isFinite(logTime.getTime()) && logTime.toISOString() === timestamp &&
        Number.isFinite(modifiedTime.getTime()) && logTime.getTime() < cutoff &&
        modifiedTime.getTime() < cutoff;
}

async function findExpiredLogs(s3, bucket, now = Date.now()) {
    const cutoff = now - RETENTION_DAYS * DAY_MS;
    const expired = [];
    let token;
    do {
        const page = await s3.send(new ListObjectsV2Command({
            Bucket: bucket,
            Prefix: PREFIX,
            ContinuationToken: token,
        }));
        expired.push(...(page.Contents || []).filter(object => isExpiredLog(object, cutoff)));
        if (page.IsTruncated && (!page.NextContinuationToken || page.NextContinuationToken === token)) {
            throw new Error('S3 returned a truncated listing without a new continuation token');
        }
        token = page.IsTruncated ? page.NextContinuationToken : undefined;
    } while (token);
    return expired;
}

async function deleteExpiredLogs(s3, bucket, objects) {
    if (objects.some(object => !object.ETag)) {
        throw new Error('Cannot delete: an eligible object has no ETag for a conditional delete');
    }
    let deleted = 0;
    for (const object of objects) {
        try {
            await s3.send(new DeleteObjectCommand({
                Bucket: bucket,
                Key: object.Key,
                IfMatch: object.ETag,
            }));
            deleted++;
        } catch (error) {
            throw new Error(`Deletion stopped after ${deleted} objects; failed on ${object.Key}: ${error.message}`, { cause: error });
        }
    }
    return deleted;
}

async function main(args) {
    if (args.length < 2 || args[0] !== '--bucket' || !['read', 'write'].includes(args[1]) ||
        args.length > 3 || (args.length === 3 && args[2] !== '--apply')) {
        throw new Error('Usage: node tools/retain-aircraft-logs.js --bucket <read|write> [--apply]');
    }
    const config = require('../config-loader');
    const bucket = args[1] === 'read' ? config.buckets.readBucket : config.buckets.writeBucket;
    if (typeof bucket !== 'string' || !bucket.trim()) throw new Error('Selected bucket is not configured');

    const s3 = new S3Client(config.s3);
    try {
        const objects = await findExpiredLogs(s3, bucket);
        const bytes = objects.reduce((total, object) => total + (object.Size || 0), 0);
        console.log(`${args.includes('--apply') ? 'Apply' : 'Preview'}: ${objects.length} logs, ${bytes} logical bytes, in ${bucket}, older than ${RETENTION_DAYS} days.`);
        for (const object of objects) console.log(object.Key);
        if (args.includes('--apply')) {
            console.log(`Deleted ${await deleteExpiredLogs(s3, bucket, objects)} objects.`);
        } else {
            console.log('No objects deleted. Add --apply to delete eligible objects.');
        }
    } finally {
        s3.destroy();
    }
}

if (require.main === module) {
    main(process.argv.slice(2)).catch(error => {
        console.error(error.message);
        process.exitCode = 1;
    });
}

module.exports = { findExpiredLogs, deleteExpiredLogs };
