import zlib

<start>  ::= <body> <crc>
<body>   ::= b"REC" <packed> <chunk>{1,3}
<packed> ::= b"\x00" | b"\x01"
<chunk>  ::= <length> <data>
<length> ::= <byte>{2}
<data>   ::= <byte>{int.from_bytes(bytes(<length>), "big")}
<crc>    ::= <byte>{4}

where bytes(<start>) == repair(<start>)

def compressed(data):
    """Whether `data` is a complete zlib stream."""
    stream = zlib.decompressobj()
    try:
        stream.decompress(data)
    except zlib.error:
        return False
    return stream.eof and not stream.unused_data

def repair(start):
    body = start.children[0]
    magic, packed, *chunks = body.children
    fixed = bytes(magic) + bytes(packed)
    for chunk in chunks:
        data = bytes(chunk.children[1])
        if bytes(packed) == b"\x01" and not compressed(data):
            data = zlib.compress(data)
        fixed += len(data).to_bytes(2, "big") + data
    return fixed + zlib.crc32(fixed).to_bytes(4, "big")
