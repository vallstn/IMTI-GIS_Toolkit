<!DOCTYPE qgis PUBLIC 'http://mrcc.com/qgis.dtd' 'SYSTEM'>
<qgis styleCategories="Symbology|Labeling" labelsEnabled="1" version="3.44.0">
  <renderer-v2 type="singleSymbol" enableorderby="0" forceraster="0">
    <symbols>
      <symbol type="fill" name="0" alpha="0.72" clip_to_extent="1">
        <layer class="SimpleFill" enabled="1" locked="0" pass="0">
          <Option type="Map">
            <Option type="QString" name="color" value="14,165,233,155"/>
            <Option type="QString" name="outline_color" value="3,105,161,255"/>
            <Option type="QString" name="outline_width" value="0.45"/>
            <Option type="QString" name="outline_width_unit" value="MM"/>
            <Option type="QString" name="style" value="solid"/>
            <Option type="QString" name="outline_style" value="solid"/>
          </Option>
        </layer>
      </symbol>
    </symbols>
  </renderer-v2>
  <labeling type="simple">
    <settings calloutType="simple">
      <text-style fieldName="round(&quot;area_ha&quot;, 2) || ' ha'" isExpression="1" fontSize="8.5" fontWeight="63" textColor="12,74,110,255">
        <text-buffer bufferDraw="1" bufferSize="0.8" bufferColor="240,249,255,230"/>
      </text-style>
      <placement placement="0" centroidWhole="1"/>
    </settings>
  </labeling>
</qgis>
