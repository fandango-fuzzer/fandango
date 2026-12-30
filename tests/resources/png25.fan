# PNG, 2x2 images of the five colour types with each of the five filter types on the first row.
# PNG filter method 0 permits each scanline to choose independently among types 0..4:
# https://www.w3.org/TR/PNG-Filters.html
<start> ::= <signature> <ihdr> <plte> <idat> <iend>
<signature> ::= b'\x89PNG\r\n\x1a\n'

<ihdr>        ::= <ihdr_len> b'IHDR' <ihdr_data> <ihdr_crc>
<ihdr_len>    ::= <u4>
<ihdr_data>   ::= <width> <height> <bitdepth> <colour_type> <compression> <filter_m> <interlace>
<width>       ::= b'\x00\x00\x00\x02'
<height>      ::= b'\x00\x00\x00\x02'
<bitdepth>    ::= b'\x08'
<colour_type> ::= b'\x00' | b'\x02' | b'\x03' | b'\x04' | b'\x06'
<compression> ::= b'\x00'
<filter_m>    ::= b'\x00'
<interlace>   ::= b'\x00'
<ihdr_crc>    ::= <u4>
where <ihdr_len> == len(bytes(<ihdr_data>)).to_bytes(4, 'big')
where <ihdr_crc> == zlib.crc32(b'IHDR' + bytes(<ihdr_data>)).to_bytes(4, 'big')

# The one-entry palette is fixed so the indexed pixels below can only name entry zero.
# Grayscale images omit PLTE as required by the PNG specification.
<plte> ::= b'' | b'\x00\x00\x00\x03PLTE\x00\x00\x00\xa7z=\xda'

<idat>      ::= <idat_len> b'IDAT' <idat_data> <idat_crc>
<idat_len>  ::= <u4>
<idat_data> ::= rb'[\x00-\xff]*' := zlib.compress(bytes(<scanline>))
<scanline>  ::= <filter1> <row1_pixels> <filter2> <row2_pixels> := zlib.decompress(bytes(<idat_data>))
<filter1>   ::= b'\x00' | b'\x01' | b'\x02' | b'\x03' | b'\x04'
<filter2>   ::= b'\x00' | b'\x01' | b'\x02' | b'\x03' | b'\x04'
<row1_pixels> ::= b'\x00\x00' | <byte>{2,8}
<row2_pixels> ::= b'\x00\x00' | <byte>{2,8}
<idat_crc>  ::= <u4>
where <idat_len> == len(bytes(<idat_data>)).to_bytes(4, 'big')
where <idat_crc> == zlib.crc32(b'IDAT' + bytes(<idat_data>)).to_bytes(4, 'big')

<iend> ::= b'\x00\x00\x00\x00' b'IEND' b'\xaeB`\x82'
<u4>   ::= <byte> <byte> <byte> <byte>

# Each row holds two pixels; bytes per pixel by colour type. A palette is present exactly for
# indexed colour, whose only entry is index 0.
where len(bytes(<row1_pixels>)) == 2 * {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[bytes(<colour_type>)[0]]
where len(bytes(<row2_pixels>)) == len(bytes(<row1_pixels>))
where (len(bytes(<plte>)) > 0) == (bytes(<colour_type>) == b'\x03')
where (bytes(<row1_pixels>) == b'\x00\x00') if (bytes(<colour_type>) == b'\x03') else True
where (bytes(<row2_pixels>) == b'\x00\x00') if (bytes(<colour_type>) == b'\x03') else True

import zlib
