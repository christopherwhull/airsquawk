#!/usr/bin/env node

const fs = require('fs');
const path = require('path');
const JSON5 = require('json5');

const root = path.resolve(__dirname, '..');
const configPath = path.join(root, 'config.json');

function usage() {
    console.log('Usage: npm run configure:data-source -- <piaware|adsblol|fdps> [options]');
    console.log('  --url <url>                 piaware/adsblol feed URL');
    console.log('  --lat <latitude>            coverage centre (default: 41)');
    console.log('  --lon <longitude>           coverage centre (default: -86)');
    console.log('  --radius-nm <nm>            adsblol: 0-250; fdps: 0-3000, 0 for the whole feed (default: 250)');
    console.log('  --max-age <seconds>         fdps: oldest position report shown (default: 60)');
    console.log('  --api-key-env <variable>    adsblol API key variable (default: ADSBLOL_API_KEY)');
    console.log('fdps needs the FDPS relay enabled (FDPS_ENABLED=true or fdps.enabled in config.json).');
}

function parseArgs(args) {
    const provider = args.shift();
    if (!['piaware', 'adsblol', 'fdps'].includes(provider)) {
        usage();
        process.exit(1);
    }

    const options = {
        provider,
        url: null,
        lat: 41,
        lon: -86,
        radiusNm: 250,
        maxAge: 60,
        apiKeyEnv: 'ADSBLOL_API_KEY',
    };

    for (let i = 0; i < args.length; i++) {
        const arg = args[i];
        if (!arg.startsWith('--')) continue;
        const key = arg.slice(2);
        const value = args[i + 1];
        if (key === 'url') options.url = value;
        if (key === 'lat') options.lat = Number(value);
        if (key === 'lon') options.lon = Number(value);
        if (key === 'radius-nm') options.radiusNm = Number(value);
        if (key === 'max-age') options.maxAge = Number(value);
        if (key === 'api-key-env') options.apiKeyEnv = value;
        i++;
    }
    return options;
}

const options = parseArgs(process.argv.slice(2));
if (!fs.existsSync(configPath)) {
    console.error(`Missing configuration file: ${configPath}`);
    process.exit(1);
}

if (options.lat < -90 || options.lat > 90) {
    console.error('--lat must be between -90 and 90');
    process.exit(1);
}
if (options.lon < -180 || options.lon > 180) {
    console.error('--lon must be between -180 and 180');
    process.exit(1);
}
const maxRadius = options.provider === 'fdps' ? 3000 : 250;
if (!Number.isFinite(options.radiusNm) || options.radiusNm < 0 || options.radiusNm > maxRadius) {
    console.error(`--radius-nm must be between 0 and ${maxRadius}`);
    process.exit(1);
}
if (!Number.isFinite(options.maxAge) || options.maxAge < 1) {
    console.error('--max-age must be 1 second or more');
    process.exit(1);
}

const config = JSON5.parse(fs.readFileSync(configPath, 'utf8'));

if (options.provider === 'fdps') {
    // The feed URL is left alone so switching back to piaware keeps the receiver or simulator URL.
    config.dataSource = {
        ...config.dataSource,
        provider: 'fdps',
        receiverLat: options.lat,
        receiverLon: options.lon,
        fdpsRadiusNm: options.radiusNm,
        fdpsMaxAgeSeconds: options.maxAge,
    };
} else {
    const url = options.url || (
        options.provider === 'adsblol'
            ? `https://api.adsb.lol/v2/point/${options.lat}/${options.lon}/${options.radiusNm}`
            : 'http://localhost:8080/data/aircraft.json'
    );
    config.dataSource = {
        ...config.dataSource,
        provider: options.provider,
        piAwareUrl: url,
        receiverTimeout: 5000,
        receiverLat: options.lat,
        receiverLon: options.lon,
        apiKeyEnv: options.apiKeyEnv,
    };
}

const temporary = `${configPath}.tmp`;
fs.writeFileSync(temporary, `${JSON.stringify(config, null, 2)}\n`, 'utf8');
fs.renameSync(temporary, configPath);

console.log(`Configured ${options.provider} datasource:`);
if (options.provider === 'fdps') {
    const area = options.radiusNm > 0 ? `within ${options.radiusNm} nm of ${options.lat}, ${options.lon}` : 'the whole FDPS feed';
    console.log(`  FAA FDPS position reports ${area}, up to ${options.maxAge} s old`);
    const relayEnabled = String(process.env.FDPS_ENABLED || config.fdps?.enabled || 'false').toLowerCase() === 'true';
    if (!relayEnabled) console.log('  WARNING: the FDPS relay is not enabled; set fdps.enabled or FDPS_ENABLED=true.');
} else {
    console.log(`  ${config.dataSource.piAwareUrl}`);
}
if (options.provider === 'adsblol') {
    console.log(`  API key environment variable: ${options.apiKeyEnv}`);
    console.log('  Set it before restart if using a keyed quota.');
}
console.log('Restart the Node server to apply the change.');
