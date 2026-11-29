<!DOCTYPE qgis PUBLIC 'http://mrcc.com/qgis.dtd' 'SYSTEM'>
<qgis styleCategories="Symbology|Labeling" labelsEnabled="1" version="3.44.0">
  <renderer-v2 type="singleSymbol" enableorderby="0" forceraster="0">
    <symbols>
      <symbol type="fill" name="0" alpha="0.65" clip_to_extent="1">
        <layer class="SimpleFill" enabled="1" locked="0" pass="0">
          <Option type="Map">
            <Option type="QString" name="color" value="20,184,166,45"/>
            <Option type="QString" name="outline_color" value="15,118,110,255"/>
            <Option type="QString" name="outline_width" value="0.75"/>
            <Option type="QString" name="outline_width_unit" value="MM"/>
            <Option type="QString" name="style" value="solid"/>
            <Option type="QString" name="outline_style" value="dash"/>
          </Option>
        </layer>
      </symbol>
    </symbols>
  </renderer-v2>
  <labeling type="simple">
    <settings calloutType="simple">
      <text-style fieldName="'WS-' || &quot;ws_id&quot; || ' (' || round(&quot;area_ha&quot;, 1) || ' ha)'" isExpression="1" fontSize="9" fontWeight="75" textColor="17,94,89,255">
        <text-buffer bufferDraw="1" bufferSize="0.9" bufferColor="255,255,255,235"/>
      </text-style>
      <placement placement="0" centroidWhole="1"/>
    </settings>
  </labeling>
</qgis>
