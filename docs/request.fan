# The first line of an HTTP request
<start>   ::= <method> " /" <path> " " <version>
<method>  ::= "GET" | "HEAD" | "POST" | "PUT" | "DELETE"
<path>    ::= <name> | <name> "/" <path>
<name>    ::= <ascii_lowercase_letter>{1,8}
<version> ::= "HTTP/1.0" | "HTTP/1.1"

# HTTP/1.0 has no PUT and DELETE
where str(<version>) == "HTTP/1.1" or str(<method>) in ["GET", "HEAD", "POST"]
