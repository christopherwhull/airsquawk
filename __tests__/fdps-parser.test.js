const { parseFdpsPayload } = require('../lib/fdps-parser');

// Shaped like an SFDPS FlightFIXM MessageCollection: a flight plan (FH) and a track report (TH).
const FIXM = `<?xml version="1.0" encoding="UTF-8"?>
<ns5:MessageCollection xmlns:ns5="http://www.faa.aero/nas/3.0" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
  <message xsi:type="ns5:FlightMessageType">
    <ns5:flight centre="ZLC" source="FH" system="ATL" timestamp="2026-12-13T05:41:01.285Z" flightType="SCHEDULED">
      <agreed><route initialFlightRules="IFR" nasRouteText="KSLC.RUGGD3.PERTY..KAMPR.LONGZ4.KDEN/0058"/></agreed>
      <aircraftDescription aircraftAddress="A6893E" registration="N649DL" wakeTurbulence="M" equipmentQualifier="L">
        <aircraftType><icaoModelIdentifier>B752</icaoModelIdentifier></aircraftType>
      </aircraftDescription>
      <arrival arrivalPoint="KDEN"><runwayPositionAndTime><runwayTime><estimated time="2026-12-13T07:28:00Z"/></runwayTime></runwayPositionAndTime></arrival>
      <departure departurePoint="KSLC"><runwayPositionAndTime><runwayTime><estimated time="2026-12-13T06:30:00Z"/></runwayTime></runwayPositionAndTime></departure>
      <flightIdentification computerId="381" siteSpecificPlanId="15" aircraftIdentification="DAL8924"/>
      <flightPlan identifier="KU2046115b" flightPlanRemarks="|NRP WXRTE"/>
      <flightStatus fdpsFlightStatus="PROPOSED"/>
      <gufi codeSpace="urn:uuid">2944bf55-fb8c-4024-9e51-7e9f35f02025</gufi>
      <requestedAirspeed><nasAirspeed uom="KNOTS">463.0</nasAirspeed></requestedAirspeed>
      <requestedAltitude><simple uom="FEET">31000.0</simple></requestedAltitude>
    </ns5:flight>
  </message>
  <message xsi:type="ns5:FlightMessageType">
    <ns5:flight centre="ZAU" source="TH" timestamp="2026-12-13T05:40:58.219Z">
      <assignedAltitude><vfrPlus uom="FEET">2500.0</vfrPlus></assignedAltitude>
      <enRoute>
        <beaconCodeAssignment><currentBeaconCode>0420</currentBeaconCode></beaconCodeAssignment>
        <position positionTime="2026-12-13T05:40:51Z" reportSource="SURVEILLANCE">
          <actualSpeed><surveillance uom="KNOTS">132.0</surveillance></actualSpeed>
          <altitude uom="FEET">4500.0</altitude>
          <position><location srsName="urn:ogc:def:crs:EPSG::4326"><pos>42.9825 -91.072222</pos></location></position>
          <trackVelocity><x uom="KNOTS">485.0</x><y uom="KNOTS">-231.0</y></trackVelocity>
        </position>
      </enRoute>
      <flightIdentification computerId="017" aircraftIdentification="N123AB"/>
      <flightStatus fdpsFlightStatus="ACTIVE"/>
      <gufi codeSpace="urn:uuid">266f2243-6753-44ee-b4c4-12410d6553d0</gufi>
    </ns5:flight>
  </message>
</ns5:MessageCollection>`;

describe('FIXM flights', () => {
    const parsed = parseFdpsPayload(FIXM);

    test('extracts one record per flight element', () => {
        expect(parsed.format).toBe('xml');
        expect(parsed.rootName).toBe('MessageCollection');
        expect(parsed.flights).toHaveLength(2);
    });

    test('reads the flight plan fields', () => {
        expect(parsed.flights[0]).toEqual({
            gufi: '2944bf55-fb8c-4024-9e51-7e9f35f02025',
            callsign: 'DAL8924',
            computerId: '381',
            flightPlanId: 'KU2046115b',
            source: 'FH',
            timestamp: '2026-12-13T05:41:01.285Z',
            centre: 'ZLC',
            flightType: 'SCHEDULED',
            status: 'PROPOSED',
            departure: 'KSLC',
            arrival: 'KDEN',
            departureTime: { estimated: '2026-12-13T06:30:00Z' },
            arrivalTime: { estimated: '2026-12-13T07:28:00Z' },
            flightRules: 'IFR',
            route: 'KSLC.RUGGD3.PERTY..KAMPR.LONGZ4.KDEN/0058',
            aircraftType: 'B752',
            aircraftAddress: 'A6893E',
            registration: 'N649DL',
            wakeTurbulence: 'M',
            equipmentQualifier: 'L',
            requestedAltitudeFt: 31000,
            requestedSpeedKt: 463,
            remarks: '|NRP WXRTE',
        });
    });

    test('reads track position, VFR altitude and keeps leading zeros in codes', () => {
        expect(parsed.flights[1]).toMatchObject({
            callsign: 'N123AB',
            computerId: '017',
            beaconCode: '0420',
            status: 'ACTIVE',
            assignedAltitudeFt: 2500,
            assignedVfr: true,
            // 485 kt east, 231 kt south: heading 115 degrees.
            position: { lat: 42.9825, lon: -91.072222, altitudeFt: 4500, speedKt: 132, trackDeg: 115, time: '2026-12-13T05:40:51Z', source: 'SURVEILLANCE' },
        });
    });

    test('adds callsigns, ICAO address and registration to the identifiers', () => {
        expect(parsed.identifiers).toEqual(expect.arrayContaining(['DAL8924', 'A6893E', 'N649DL', 'N123AB']));
    });
});

test('parses namespaced flight-plan XML', () => {
    const xml = `<?xml version="1.0"?>
    <ns0:Flight xmlns:ns0="urn:test">
      <ns0:FlightIdentifier>AAL1951</ns0:FlightIdentifier>
      <ns0:AircraftAddress>ADE66F</ns0:AircraftAddress>
      <ns0:Origin>KDFW</ns0:Origin>
      <ns0:Destination>KORD</ns0:Destination>
      <ns0:RouteText>KDFW J42 STL VOR KORD</ns0:RouteText>
      <ns0:RequestedAltitude>36000</ns0:RequestedAltitude>
    </ns0:Flight>`;

    const parsed = parseFdpsPayload(xml);

    expect(parsed.format).toBe('xml');
    expect(parsed.rootName).toBe('Flight');
    expect(parsed.fields.identifier).toEqual(['AAL1951']);
    expect(parsed.fields.icaoAddress).toEqual(['ADE66F']);
    expect(parsed.fields.origin).toEqual(['KDFW']);
    expect(parsed.fields.destination).toEqual(['KORD']);
    expect(parsed.fields.route).toEqual(['KDFW J42 STL VOR KORD']);
    expect(parsed.identifiers).toEqual(expect.arrayContaining(['AAL1951', 'ADE66F']));
});

test('parses JSON flight-plan updates', () => {
    const parsed = parseFdpsPayload(JSON.stringify({
        callsign: 'UAL123',
        icaoAddress: 'abc123',
        dep: 'KSFO',
        dst: 'KDEN',
    }));

    expect(parsed.format).toBe('json');
    expect(parsed.identifiers).toEqual(expect.arrayContaining(['UAL123', 'abc123']));
});
