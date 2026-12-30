import copy
import warnings
from collections import deque
from collections.abc import Callable, Generator, Iterable, Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, Optional, TypeVar, cast

from fandango.language.symbols import (
    NonTerminal,
    Slice,
    Symbol,
    SymbolType,
    Terminal,
)
from fandango.language.tree_value import (
    BYTES_TO_STRING_ENCODING,
    DIRECT_ACCESS_METHODS_BASE_TO_FIRST_ARG_TYPE,
    DIRECT_ACCESS_METHODS_BASE_TO_UNDERLYING_TYPE,
    STRING_TO_BYTES_ENCODING,
    TreeValue,
    TreeValueType,
    append_parts,
)

if TYPE_CHECKING:
    import fandango


# Recursive type for tree structure
T = TypeVar("T")
if TYPE_CHECKING:
    TreeTuple = tuple[T, list["TreeTuple[T]"]]
else:
    TreeTuple = tuple[T, list]  # beartype falls over with recursive types


class ProtocolMessage:
    """
    Holds information about a message in a protocol.
    """

    def __init__(
        self, sender: str, recipient: Optional[str], msg: "DerivationTree"
    ) -> None:
        self.msg = msg
        self.sender = sender
        self.recipient = recipient

    def __repr__(self) -> str:
        return str(self)

    def __str__(self) -> str:
        if self.recipient is None:
            return f"({self.sender} -> {self.recipient}): {str(self.msg)}"
        else:
            return f"({self.sender}): {str(self.msg)}"


class StepException(Exception):
    def __init__(self, message: str) -> None:
        super().__init__(f"StepException: {message}")


class PathStep:
    def __init__(self, index: int):
        self.index = index

    def __eq__(self, other: Any) -> bool:
        return isinstance(other, self.__class__) and self.__dict__ == other.__dict__

    def __hash__(self) -> int:
        return hash(self.index)


class SourceStep(PathStep):
    def __init__(self, index: int) -> None:
        super().__init__(index)


class ChildStep(PathStep):
    def __init__(self, index: int) -> None:
        super().__init__(index)


def index_by_reference(lst: Iterable[T], target: T) -> Optional[int]:
    for i, item in enumerate(lst):
        if item is target:  # compare reference, not data
            return i
    return None


def forward_to_tree_value_methods(
    function_names: list[str],
) -> Callable[[type], type]:
    """
    Decorator to add methods to a class, delegating to the result of `value().method(self)`.
    """

    def make_method(name: str) -> Callable[[Any], Any]:
        def method(self: "DerivationTree", *args: Any, **kwargs: Any) -> Any:
            return getattr(self.value(), name)(*args, **kwargs)

        return method

    def decorator(cls: type) -> type:
        for name in function_names:
            # Check if the method is actually implemented on the class itself, not inherited
            if name in cls.__dict__:
                warnings.warn(
                    f"Method {name} already exists on {cls.__name__}, skipping",
                    Warning,
                    stacklevel=2,
                )
            else:
                setattr(cls, name, make_method(name))
        return cls

    return decorator


# Count of constructed nodes, used by Tablao's node budget. A module-level cell rather than
# a class attribute, which would invalidate CPython's attribute caches on every construction.
_NODES_CREATED = [0]


def nodes_created() -> int:
    """How many `DerivationTree` nodes this process has constructed."""
    return _NODES_CREATED[0]


@forward_to_tree_value_methods(DIRECT_ACCESS_METHODS_BASE_TO_FIRST_ARG_TYPE)
@forward_to_tree_value_methods(DIRECT_ACCESS_METHODS_BASE_TO_UNDERLYING_TYPE)
class DerivationTree:
    """
    This class is used to represent a node in the derivation tree.
    """

    def __init__(
        self,
        symbol: Symbol,
        children: Optional[list["DerivationTree"]] = None,
        *,
        parent: Optional["DerivationTree"] = None,
        sources: Optional[list["DerivationTree"]] = None,
        sender: Optional[str] = None,
        recipient: Optional[str] = None,
        read_only: Optional[bool] = False,
        origin_repetitions: Optional[list[tuple[str, int, int]]] = None,
    ) -> None:
        """
        Create a new derivation tree node.
        :param symbol: The symbol for this node (type Symbol)
        :param children: The children of this node (a list of DerivationTree)
        :param parent: (optional) The parent of this node (a DerivationTree node)
        :param sources: (optional) The sources of this node (a list of DerivationTrees used in generators to produce this node)
        :param read_only: If True, the node is read-only and cannot be modified (default: False)
        """
        if not isinstance(symbol, Symbol):
            raise TypeError(f"Expected Symbol, got {type(symbol)}")
        assert isinstance(symbol, (Terminal, NonTerminal, Slice)), (
            f"Received symbol of type {type(symbol)}"
        )

        _NODES_CREATED[0] += 1
        self.hash_cache: Optional[int] = None
        self._parent: Optional[DerivationTree] = None
        self._sender = sender
        self._recipient = recipient
        self._symbol = symbol
        self._children: list[DerivationTree] = []
        self._sources: list[DerivationTree] = []  # init first
        if sources is not None:
            self.sources = sources  # use setter
        if origin_repetitions is None:
            origin_repetitions = []
        self.origin_repetitions: list[tuple[str, int, int]] = origin_repetitions
        self.read_only = read_only
        self._size: Optional[int] = None
        self.set_children(children or [])
        self._parent = parent

    def __len__(self) -> int:
        return len(self._children)

    def count_terminals(self) -> int:
        count = 0
        pending: list[DerivationTree] = [self]
        while pending:
            node = pending.pop()
            if node.symbol.is_terminal:
                count += 1
            else:
                pending.extend(node._children)
        return count

    def size(self) -> int:
        if self._size is not None:
            return self._size
        # Without recursion, like __hash__: the nodes without a cached size, then their sizes from the leaves up
        unsized: list[DerivationTree] = []
        pending: list[DerivationTree] = [self]
        while pending:
            node = pending.pop()
            unsized.append(node)
            for child in node._children:
                if child._size is None:
                    pending.append(child)
        for node in reversed(unsized):
            total = 1
            for child in node._children:
                assert child._size is not None
                total += child._size
            node._size = total
        assert self._size is not None
        return self._size

    @property
    def symbol(self) -> Terminal | NonTerminal | Slice:
        return self._symbol

    @symbol.setter
    def symbol(self, symbol: Symbol) -> None:
        assert isinstance(symbol, (Terminal, NonTerminal, Slice)), (
            f"Received symbol of type {type(symbol)}"
        )
        self._symbol = symbol
        self.invalidate_hash(update_size=False)

    @property
    def nonterminal(self) -> NonTerminal:
        """
        Returns the non-terminal symbol of this node.
        Raises TypeError if the symbol is not a NonTerminal.
        """
        if not self._symbol.is_non_terminal:
            raise TypeError(f"Symbol {self._symbol} is not a nonterminal")
        return cast(NonTerminal, self._symbol)

    @property
    def terminal(self) -> Terminal:
        """
        Returns the terminal symbol of this node.
        Raises TypeError if the symbol is not a Terminal.
        """
        if not self._symbol.is_terminal:
            raise TypeError(f"Symbol {self._symbol} is not a terminal")
        return cast(Terminal, self._symbol)

    @property
    def is_terminal(self) -> bool:
        """
        True is the node represents a terminal symbol.
        """
        return self.symbol.is_terminal

    @property
    def is_non_terminal(self) -> bool:
        """
        True is the node represents a nonterminal symbol.
        """
        return self.symbol.is_non_terminal

    def invalidate_hash(self, update_size: bool = True) -> None:
        # invalidate hash from self to root node iteratively
        node: Optional[DerivationTree] = self
        while node is not None:
            node.hash_cache = None
            if update_size:
                node._size = None
            node = node._parent

    @property
    def sender(self) -> Optional[str]:
        return self._sender

    @sender.setter
    def sender(self, sender: Optional[str]) -> None:
        self._sender = sender
        self.invalidate_hash(update_size=False)

    @property
    def recipient(self) -> Optional[str]:
        return self._recipient

    @recipient.setter
    def recipient(self, recipient: Optional[str]) -> None:
        self._recipient = recipient
        self.invalidate_hash(update_size=False)

    def get_path(self) -> list["DerivationTree"]:
        path: list[DerivationTree] = []
        current: Optional[DerivationTree] = self
        while current is not None:
            path.insert(0, current)
            current = current.parent
        return path

    def set_all_read_only(self, read_only: bool) -> None:
        """
        Sets self as well as all children and sources to read-only.
        This signals other classes, that this subtree should not be modified.
        """
        stack = [self]
        while stack:
            node = stack.pop()
            node.read_only = read_only
            stack.extend(node._children)
            stack.extend(node._sources)

    def protocol_msgs(self, reverse: bool = False) -> Iterator[ProtocolMessage]:
        """
        Yields all protocol messages present in the current DerivationTree and children, last message first if reverse is set.
        """
        pending: list[DerivationTree] = [self]
        while pending:
            node = pending.pop()
            if not isinstance(node.symbol, NonTerminal):
                continue
            if node.sender is not None:
                yield ProtocolMessage(node.sender, node.recipient, node)
                continue
            pending.extend(node._children if reverse else reversed(node._children))

    def append(
        self,
        hookin_path: tuple[tuple[NonTerminal, bool], ...],
        tree: "DerivationTree",
        read_only_new_nodes: bool = False,
    ) -> None:
        """
        Appends a given DerivationTree to the current subtree at the specified hookin_path.

        :param hookin_path: A tuple of (NonTerminal, bool) pairs indicating the path to append the tree. If the bool
        is set to true, a new node is created for the NonTerminal.
        :param tree: The DerivationTree to append.
        :param read_only_new_nodes: If True, the nodes created along hookin_path are read-only.
        """
        node = self
        for next_nt, add_new_node in hookin_path:
            if add_new_node:
                node.add_child(DerivationTree(next_nt, read_only=read_only_new_nodes))
            elif (
                len(node.children) == 0
                or not isinstance(node.children[-1].symbol, NonTerminal)
                or node.children[-1].symbol.name() != next_nt.name()
            ):
                raise ValueError("Invalid hookin_path!")
            node = node.children[-1]
        node.add_child(tree)

    def set_children(self, children: list["DerivationTree"]) -> None:
        self._children = children
        for child in self._children:
            child._parent = self
        self.invalidate_hash()

    @property
    def sources(self) -> list["DerivationTree"]:
        return self._sources

    @sources.setter
    def sources(self, source: list["DerivationTree"]) -> None:
        if source is None:
            self._sources = []
        else:
            self._sources = source
        for param in self._sources:
            param._parent = self

    def add_child(self, child: "DerivationTree") -> None:
        self._children.append(child)
        child._parent = self
        self.invalidate_hash()

    def remove_child(self, *, index: int = -1) -> "DerivationTree":
        child = self._children.pop(index)
        child._parent = None
        self.invalidate_hash()
        return child

    def find_subtrees(
        self, symbol: NonTerminal | str
    ) -> Generator["DerivationTree", None, None]:
        """
        Recursive, breadth-first search to find all trees with the given non-terminal symbol under this tree, including sources of generators.

        :param symbol: The non-terminal symbol to find.
        :return: A generator of all trees with the given non-terminal symbol under this tree.
        """
        if isinstance(symbol, str):
            symbol = NonTerminal(symbol)
        else:
            assert isinstance(symbol, NonTerminal)
        # Every node of the tree is visited at every search, so each visit is kept short:
        # a symbol is told by its name first, and by `==` only where the name is the same.
        kind, name = type(symbol), symbol._value._value
        queue = deque([self])
        take, add = queue.popleft, queue.extend
        while queue:
            current = take()
            found = current._symbol
            if found is symbol or (type(found) is kind and found._value._value == name):
                if found.is_non_terminal and found == symbol:
                    yield current
            if current._children:
                add(current._children)
            if current._sources:
                add(current._sources)

    def find_all_trees(self, symbol: NonTerminal | str) -> list["DerivationTree"]:
        warnings.warn(
            "Use find_subtrees instead [deprecated after version 1.1.1]",
            category=DeprecationWarning,
            stacklevel=2,
        )
        return list(self.find_subtrees(symbol))

    def find_direct_trees(self, symbol: NonTerminal) -> list["DerivationTree"]:
        return [
            child
            for child in [*self._children, *self._sources]
            if child.symbol == symbol
        ]

    def find_by_origin(self, node_id: str) -> list["DerivationTree"]:
        """
        Return all non-terminal subtrees, including this tree, that stem from the repetition `node_id`.
        Subtrees are returned in post-order, children before their parent.
        """
        trees = []
        # Post-order is the reverse of a pre-order that takes the children from the right:
        # a node is checked when it is taken, and what it has below is put on the stack
        # from the left, so that the rightmost is taken next.
        non_terminal = SymbolType.NON_TERMINAL
        pending: list[DerivationTree] = [self]
        take, put = pending.pop, pending.append
        while pending:
            node = take()
            for origin in node.origin_repetitions:
                if origin[0] == node_id:
                    trees.append(node)
                    break
            for child in node._children:
                if child._symbol._type is non_terminal:
                    put(child)
            for source in node._sources:
                if source._symbol._type is non_terminal:
                    put(source)
        trees.reverse()
        return trees

    def repetition_origins(self) -> set[str]:
        """
        Return the ids of the repetitions that a subtree, or this tree, stems from: the `node_id`s
        that `find_by_origin` finds a tree for, in one walk for all of them.
        """
        origins: set[str] = set()
        non_terminal = SymbolType.NON_TERMINAL
        pending: list[DerivationTree] = [self]
        take, put = pending.pop, pending.append
        while pending:
            node = take()
            for origin in node.origin_repetitions:
                origins.add(origin[0])
            for child in node._children:
                if child._symbol._type is non_terminal:
                    put(child)
            for source in node._sources:
                if source._symbol._type is non_terminal:
                    put(source)
        return origins

    def _is_repetition_origin(self, node_id: str) -> bool:
        """
        Return whether this tree stems from an iteration of the repetition `node_id`.
        """
        return any(
            o_node_id == node_id
            for o_node_id, _o_iter_id, _rep in self.origin_repetitions
        )

    def __getitem__(self, item: Any) -> "DerivationTree":
        if isinstance(item, list) and len(item) == 1:
            item = item[0]
        items = self._children.__getitem__(item)
        if isinstance(items, list):
            return SliceTree(items)
        else:
            assert isinstance(items, DerivationTree)
            return items

    def __getstate__(self) -> dict[str, Any]:
        state = self.__dict__.copy()
        # don't serialize caches, as these aren't stable across processes
        state["hash_cache"] = None
        return state

    def get_last_by_path(self, path: list[NonTerminal]) -> "DerivationTree":
        symbol = path[0]
        if self.symbol == symbol:
            if len(path) == 1:
                return self
            else:
                return self._get_last_by_path(path[1:])
        raise IndexError(f"No such path in tree: {path} Tree: {self}")

    def _get_last_by_path(self, path: list[NonTerminal]) -> "DerivationTree":
        node = self
        for index, symbol in enumerate(path):
            last_child = node._last_child_with_symbol(symbol)
            if last_child is None:
                raise IndexError(
                    f"No such path in tree: {path[index:]} Tree: {node.get_root(stop_at_argument_begin=True)}"
                )
            node = last_child
        return node

    def _last_child_with_symbol(self, symbol: Symbol) -> Optional["DerivationTree"]:
        for child in self._children[::-1]:
            if child.symbol == symbol:
                return child
        return None

    def __str__(self) -> str:
        return str(self.value())

    def __int__(self) -> int:
        return int(self.value())

    def __bytes__(self) -> bytes:
        return bytes(self.value())

    def __hash__(self) -> int:
        """
        Computes a hash of the derivation tree based on its structure and symbols.
        """
        if self.hash_cache is not None:
            return self.hash_cache

        unhashed: list[DerivationTree] = []
        pending: list[DerivationTree] = [self]
        while pending:
            node = pending.pop()
            unhashed.append(node)
            pending.extend(
                child for child in node._children if child.hash_cache is None
            )

        for node in reversed(unhashed):
            node.hash_cache = hash(
                (
                    node.symbol,
                    node.sender,
                    node.recipient,
                    tuple(hash(child) for child in node._children),
                )
            )
        assert self.hash_cache is not None
        return self.hash_cache

    def __tree__(self) -> TreeTuple[Symbol]:
        return self.symbol, [child.__tree__() for child in self._children]

    @staticmethod
    def from_tree(tree: TreeTuple[str]) -> "DerivationTree":
        symbol, children = tree
        new_symbol: Symbol
        if symbol.startswith("<") and symbol.endswith(">"):
            new_symbol = NonTerminal(symbol)
        else:
            new_symbol = Terminal(symbol)
        parsed_children = [DerivationTree.from_tree(child) for child in children]
        return DerivationTree(new_symbol, parsed_children)

    def deepcopy(
        self,
        *,
        copy_children: bool = True,
        copy_params: bool = True,
        copy_parent: bool = True,
    ) -> "DerivationTree":
        return self.__deepcopy__(
            None,
            copy_children=copy_children,
            copy_params=copy_params,
            copy_parent=copy_parent,
        )

    def __deepcopy__(
        self,
        memo: Optional[dict[int, Any]],
        copy_children: bool = True,
        copy_params: bool = True,
        copy_parent: bool = True,
    ) -> "DerivationTree":
        if memo is None:
            memo = {}
        if id(self) in memo:
            res = memo[id(self)]
            assert isinstance(res, DerivationTree)
            return res

        # Create a new instance without copying the parent
        copied = self._bare_copy()
        memo[id(self)] = copied

        # Deepcopy the children.
        if copy_children:
            todo = [self]
            copied_nodes = [self]
            while todo:
                node = todo.pop()
                for child in node._children:
                    if id(child) not in memo:
                        memo[id(child)] = child._bare_copy()
                        todo.append(child)
                        copied_nodes.append(child)
            for node in copied_nodes:
                node_copy = memo[id(node)]
                kids = [memo[id(c)] for c in node._children]
                node_copy._children = kids
                for kid in kids:
                    kid._parent = node_copy
                if node is not self and node._sources:
                    node_copy.sources = copy.deepcopy(node._sources, memo)

        # Set the parent to None or update if necessary
        if copy_parent and self._parent is not None:
            copied._parent = copy.deepcopy(self._parent, memo)
        if copy_params and self._sources:
            copied.sources = copy.deepcopy(self._sources, memo)

        return copied

    def _bare_copy(self) -> "DerivationTree":
        """
        A copy of this node alone: without children, sources or parent, as `__deepcopy__`
        builds every node before it links them. It sets the fields directly instead of
        calling the constructor, whose checks this node has passed; copying a tree is most
        of what replacing a subtree costs.
        """
        copied = DerivationTree.__new__(DerivationTree)
        _NODES_CREATED[0] += 1
        copied.hash_cache = None
        copied._parent = None
        copied._sender = self._sender
        copied._recipient = self._recipient
        copied._symbol = self._symbol
        copied._children = []
        copied._sources = []
        copied.origin_repetitions = list(self.origin_repetitions)
        copied.read_only = self.read_only
        copied._size = None
        return copied

    def should_be_serialized_to_bytes(self) -> bool:
        """
        Return true if the derivation tree should be serialized to bytes.
        """
        return self._contains_type(
            TreeValueType.TRAILING_BITS_ONLY
        ) or self._contains_type(TreeValueType.BYTES)

    def _contains_type(self, tp: TreeValueType) -> bool:
        """
        Return true if the derivation tree contains any terminal symbols of type `tp` (say, `int` or `bytes`).
        """
        pending: list[DerivationTree] = [self]
        while pending:
            node = pending.pop()
            if node.symbol.is_terminal and node.symbol.is_type(tp):
                return True
            pending.extend(node._children)
        return False

    def contains_bits(self) -> bool:
        """
        Return true iff the derivation tree contains any bits (0 or 1).
        """
        return self._contains_type(TreeValueType.TRAILING_BITS_ONLY)

    def contains_bytes(self) -> bool:
        """
        Return true iff the derivation tree contains any byte strings.
        """
        return self._contains_type(TreeValueType.BYTES)

    def to_string(self, *, encoding: str = BYTES_TO_STRING_ENCODING) -> str:
        """
        Convert the derivation tree to a string.
        """
        return self.value().to_string(bytes_to_str_encoding=encoding)

    def to_bits(self, *, encoding: str = STRING_TO_BYTES_ENCODING) -> str:
        """
        Convert the derivation tree to a sequence of bits (0s and 1s).

        """
        return self.value().to_bits(str_to_bytes_encoding=encoding)

    def to_bytes(self, encoding: str = STRING_TO_BYTES_ENCODING) -> bytes:
        """
        Convert the derivation tree to a sequence of bytes.
        String elements are encoded according to `encoding`.
        """
        return self.value().to_bytes(str_to_bytes_encoding=encoding)

    def to_int(self, encoding: str = STRING_TO_BYTES_ENCODING) -> int:
        return self.value().to_int(str_to_bytes_encoding=encoding)

    def to_tree(self, indent: int = 0, start_indent: int = 0) -> str:
        """
        Pretty-print the derivation tree (for visualization).
        """
        s = "  " * start_indent + "Tree(" + self.symbol.format_as_spec()
        if len(self._children) == 1 and len(self._sources) == 0:
            s += ", " + self._children[0].to_tree(indent, start_indent=0)
        else:
            has_children = False
            for child in self._children:
                s += ",\n" + child.to_tree(indent + 1, start_indent=indent + 1)
                has_children = True
            if len(self._sources) > 0:
                s += ",\n" + "  " * (indent + 1) + "sources=[\n"
                for child in self._sources:
                    s += child.to_tree(indent + 2, start_indent=indent + 2) + ",\n"
                    has_children = True
                s += "  " * (indent + 1) + "]"
            if has_children:
                s += "\n" + "  " * indent
        s += ")"
        return s

    def to_repr(self, indent: int = 0, start_indent: int = 0) -> str:
        """
        Output the derivation tree in internal representation.
        """
        s = "  " * start_indent + "DerivationTree(" + self.symbol.format_as_spec()
        if len(self._children) == 1 and len(self._sources) == 0:
            s += ", [" + self._children[0].to_repr(indent, start_indent=0) + "])"
        elif len(self._children + self._sources) >= 1:
            s += ",\n" + "  " * indent + "  [\n"
            for child in self._children:
                s += child.to_repr(indent + 2, start_indent=indent + 2)
                s += ",\n"
            s += "  " * indent + "  ]\n" + "  " * indent + ")"

            if len(self._sources) > 0:
                s += ",\n" + "  " * (indent + 1) + "sources=[\n"
                for source in self._sources:
                    s += source.to_repr(indent + 2, start_indent=indent + 2)
                    s += ",\n"
                s += "  " * indent + "  ]\n" + "  " * indent + ")"
        else:
            s += ")"
        return s

    def to_grammar(
        self, include_position: bool = True, include_value: bool = True
    ) -> str:
        """
        Output the derivation tree as (specialized) grammar
        """

        def _to_grammar(
            node: "DerivationTree",
            indent: int = 0,
            start_indent: int = 0,
            bit_count: int = -1,
            byte_count: int = 0,
        ) -> tuple[str, int, int]:
            """
            Output the derivation tree as (specialized) grammar
            """
            assert isinstance(node.symbol, NonTerminal)

            s = "  " * start_indent + f"{node.symbol.name()} ::="
            terminal_symbols = 0

            position = f"  # Position {byte_count:#06x} ({byte_count})"
            max_bit_count = bit_count - 1

            for child in node._children:
                assert not isinstance(child.symbol, Slice)
                if child.symbol.is_non_terminal:
                    s += f" {child.symbol.format_as_spec()}"
                else:
                    terminal = cast(Terminal, child.symbol)
                    s += " " + terminal.format_as_spec()
                    terminal_symbols += 1
                    if terminal.is_type(TreeValueType.TRAILING_BITS_ONLY):
                        if bit_count <= 0:
                            bit_count = 7
                            max_bit_count = 7
                        else:
                            bit_count -= 1
                            if bit_count == 0:
                                byte_count += 1
                    else:
                        byte_count += terminal.count_bytes()
                        bit_count = -1

                # s += f" (bit_count={bit_count}, byte_count={byte_count})"

            if len(node._sources) > 0:
                # We don't know the grammar, so we report a symbolic generator
                s += (
                    " := f("
                    + ", ".join(
                        [param.symbol.format_as_spec() for param in node._sources]
                    )
                    + ")"
                )

            have_position = False
            if include_position and terminal_symbols > 0:
                have_position = True
                s += position
                if bit_count >= 0:
                    if max_bit_count != bit_count:
                        s += f", bits {max_bit_count}-{bit_count}"
                    else:
                        s += f", bit {bit_count}"

            if include_value and len(node._children) >= 2:
                s += "  # " if not have_position else "; "
                s += node.to_value()

            for child in node._children:
                if child.symbol.is_non_terminal:
                    child_str, bit_count, byte_count = _to_grammar(
                        child,
                        indent + 1,
                        start_indent=indent + 1,
                        bit_count=bit_count,
                        byte_count=byte_count,
                    )
                    s += "\n" + child_str

                for param in child._sources:
                    child_str, _, _ = _to_grammar(
                        param, indent + 2, start_indent=indent + 1
                    )
                    s += "\n  " + child_str

            return s, bit_count, byte_count

        return _to_grammar(self)[0]

    def __repr__(self) -> str:
        return self.to_repr()

    def _split_end(self, copy_tree: bool = True) -> "DerivationTree":
        inst = self
        if copy_tree:
            inst = copy.deepcopy(self)
        inst._apply_end_cut(*inst._end_cut())
        return inst

    def prefix(self, copy_tree: bool = True) -> "DerivationTree":
        ref_tree = self._split_end(copy_tree)
        assert ref_tree.parent is not None
        ref_tree = ref_tree.parent
        ref_tree.remove_child(index=-1)
        return ref_tree

    def get_root(self, stop_at_argument_begin: bool = False) -> "DerivationTree":
        root = self
        while root.parent is not None and not (
            root in root.parent.sources and stop_at_argument_begin
        ):
            root = root.parent
        return root

    @contextmanager
    def split_end_context(self) -> Iterator["DerivationTree"]:
        """
        Temporarily cuts the tree off after this node and yields it.
        This means that this tree is the last child of its parent recursively along
        the entire right-most path to the root.
        Restores the original tree when the block exits.
        """
        detached, kept_children_by_parent = self._end_cut()
        old_parent = detached.parent if detached is not None else None
        old_children_by_parent = [
            (parent, parent.children) for parent, _ in kept_children_by_parent
        ]
        try:
            self._apply_end_cut(detached, kept_children_by_parent)
            yield self
        finally:
            for parent, old_children in old_children_by_parent:
                parent.set_children(old_children)
            if detached is not None:
                detached.parent = old_parent

    def _end_cut(
        self,
    ) -> tuple[
        Optional["DerivationTree"],
        list[tuple["DerivationTree", list["DerivationTree"]]],
    ]:
        """
        Returns the argument root to detach (None if the path reaches the tree root)
        and each parent on the path up from this node with its children up to and
        including the one on that path.
        """
        kept_children_by_parent: list[tuple[DerivationTree, list[DerivationTree]]] = []
        node = self
        while node.parent is not None and node not in node.parent.sources:
            me_idx = index_by_reference(node.parent.children, node)
            if me_idx is None:
                raise ValueError("self not found in parent's children")
            kept_children_by_parent.append(
                (node.parent, node.parent.children[: (me_idx + 1)])
            )
            node = node.parent
        detached = node if node.parent is not None else None
        return detached, kept_children_by_parent

    @staticmethod
    def _apply_end_cut(
        detached: Optional["DerivationTree"],
        kept_children_by_parent: list[tuple["DerivationTree", list["DerivationTree"]]],
    ) -> None:
        """Detaches the argument root and truncates the children of each parent."""
        if detached is not None:
            detached.parent = None
        for parent, keep_children in reversed(kept_children_by_parent):
            parent.set_children(keep_children)

    def get_choices_path(self) -> tuple[PathStep, ...]:
        current = self
        path: list[PathStep] = []
        while current.parent is not None:
            parent = current.parent
            child_idx = index_by_reference(parent.children, current)
            if child_idx is not None:
                path.append(ChildStep(child_idx))
            else:
                source_idx = index_by_reference(parent.sources, current)
                if source_idx is None:
                    try:
                        # Fallback: If current node reference is not in parent.sources, try to get it by value.
                        source_idx = parent.sources.index(current)
                    except ValueError as err:
                        raise StepException(
                            f"Cannot find {current.to_repr()} in parent.children: {parent.children} or parent.sources: {parent.sources}"
                        ) from err
                else:
                    path.append(SourceStep(source_idx))
            current = parent
        return tuple(path[::-1])

    def replace(
        self,
        grammar: "fandango.language.grammar.grammar.Grammar",  # has to be full path, otherwise beartype complains because of a circular import with grammar
        tree_to_replace: "DerivationTree",
        new_subtree: "DerivationTree",
    ) -> "DerivationTree":
        return self.replace_multiple(grammar, [(tree_to_replace, new_subtree)])

    def replace_multiple(
        self,
        grammar: "fandango.language.grammar.grammar.Grammar",  # full path to avoid circular import
        replacements: list[tuple["DerivationTree", "DerivationTree"]],
        current_path: Optional[tuple[PathStep, ...]] = None,
    ) -> "DerivationTree":
        """
        Replace the subtree rooted at the given node with the new subtree.
        """
        path_to_replacement = dict()
        for replacee, replacement in replacements:
            path_to_replacement[replacee.get_choices_path()] = replacement

        replacement_path_prefixes = {
            path[:length]
            for path in path_to_replacement
            for length in range(len(path) + 1)
        }
        if current_path is None:
            current_path = self.get_choices_path()

        return self._replace_multiple(
            grammar, path_to_replacement, replacement_path_prefixes, current_path
        )

    def _replace_multiple(
        self,
        grammar: "fandango.language.grammar.grammar.Grammar",  # full path to avoid circular import
        path_to_replacement: dict[tuple[PathStep, ...], "DerivationTree"],
        replacement_path_prefixes: set[tuple[PathStep, ...]],
        current_path: tuple[PathStep, ...],
    ) -> "DerivationTree":
        if current_path not in replacement_path_prefixes:
            unchanged_copy = self.deepcopy(copy_parent=False)
            unchanged_copy._parent = self.parent
            return unchanged_copy

        if (
            current_path in path_to_replacement
            and self.symbol == path_to_replacement[current_path].symbol
            and not self.read_only
        ):
            new_subtree = path_to_replacement[current_path].deepcopy(
                copy_children=True, copy_params=False, copy_parent=False
            )
            new_subtree._parent = self.parent
            new_subtree.origin_repetitions = list(self.origin_repetitions)
            # Replacements below this one were meant for the subtree it replaces, not for the new one
            # We ignore replacements targeting other replacements — they're changed in the next iteration of fixing
            grammar.populate_sources(new_subtree)
            return new_subtree

        regen_children = False
        regen_params = False
        new_children = []
        sources = []
        for i, param in enumerate(self._sources):
            new_param = param._replace_multiple(
                grammar,
                path_to_replacement,
                replacement_path_prefixes,
                current_path + (SourceStep(i),),
            )
            sources.append(new_param)
            if new_param != param:
                regen_children = True
        for i, child in enumerate(self._children):
            new_child = child._replace_multiple(
                grammar,
                path_to_replacement,
                replacement_path_prefixes,
                current_path + (ChildStep(i),),
            )
            new_children.append(new_child)
            if new_child != child:
                regen_params = True

        new_tree = DerivationTree(
            self.symbol,
            new_children,
            parent=self.parent,
            sender=self.sender,
            recipient=self.recipient,
            sources=sources,
            read_only=self.read_only,
            origin_repetitions=list(self.origin_repetitions),
        )

        # Update children match generator parameters, if parameters updated
        if new_tree.symbol not in grammar.generators:
            new_tree.sources = []
            return new_tree

        if regen_children:
            self_is_generator_child = False
            current = self
            current_parent = self.parent
            while current_parent is not None:
                if current in current_parent.sources:
                    break
                elif current in current_parent.children and grammar.is_use_generator(
                    current_parent
                ):
                    self_is_generator_child = True
                    break
                current = current_parent
                current_parent = current_parent.parent

            # Trees generated by generators don't contain children generated with other generators.
            if self_is_generator_child:
                new_tree.sources = []
            else:
                new_tree.set_children(grammar.derive_generator_output(new_tree))
                for child in new_tree.children:
                    child.set_all_read_only(True)
        elif regen_params:
            new_tree.sources = grammar.derive_sources(new_tree)

        return new_tree

    def get_non_terminal_symbols(
        self, exclude_read_only: bool = True
    ) -> set[NonTerminal]:
        """
        Retrieve all non-terminal symbols present in the derivation tree.
        """
        symbols = set()
        pending: list[DerivationTree] = [self]
        while pending:
            node = pending.pop()
            if node.symbol.is_non_terminal and not (
                exclude_read_only and node.read_only
            ):
                symbols.add(node.nonterminal)
            pending.extend(node._children)
            pending.extend(node._sources)
        return symbols

    def find_all_nodes(
        self, symbol: NonTerminal, exclude_read_only: bool = True
    ) -> list["DerivationTree"]:
        """
        Find all nodes in the derivation tree with the given non-terminal symbol.
        """
        if isinstance(symbol, str):
            symbol = NonTerminal(symbol)
        nodes = []
        kind, name = type(symbol), symbol._value._value
        non_terminal = SymbolType.NON_TERMINAL
        # Pre-order, children before sources, as the recursion this replaces
        pending: list[DerivationTree] = [self]
        take = pending.pop
        while pending:
            node = take()
            found = node._symbol
            if found._type is not non_terminal:
                continue
            if (
                (
                    found is symbol
                    or (type(found) is kind and found._value._value == name)
                )
                and found == symbol
                and not (exclude_read_only and node.read_only)
            ):
                nodes.append(node)
            if node._sources:
                pending.extend(reversed(node._sources))
            if node._children:
                pending.extend(reversed(node._children))
        return nodes

    @property
    def children(self) -> list["DerivationTree"]:
        """
        Return the children of the current node.
        """
        return self._children

    @property
    def parent(self) -> Optional["DerivationTree"]:
        """
        Return the parent node of the current node.
        """
        return self._parent

    @parent.setter
    def parent(self, parent: Optional["DerivationTree"]) -> None:
        self._parent = parent

    def children_values(self) -> list[TreeValue]:
        """
        Return values of all direct children
        """
        return [node.value() for node in self.children]

    def flattened(self) -> list["DerivationTree"]:
        """
        Flatten the derivation tree into a list of DerivationTrees.
        """
        flat: list[DerivationTree] = []
        remaining: list[DerivationTree] = [self]
        while remaining:
            node = remaining.pop()
            flat.append(node)
            remaining.extend(reversed(node._children))
        return flat

    def descendants(self) -> list["DerivationTree"]:
        """
        Return all descendants of the current node
        """
        return self.flattened()[1:]

    def descendant_values(self) -> list[TreeValue]:
        """
        Return all descendants of the current node
        """
        values = [node.value() for node in self.descendants()]
        return values

    def get_index(self, target: "DerivationTree") -> int:
        """
        Get the index of the target node in the tree.
        """
        flat = self.flattened()
        try:
            return flat.index(target)
        except ValueError:
            return -1

    def value(self) -> TreeValue:
        if self.symbol.is_terminal:
            return self.symbol.value()

        # Each node's value is its children's appended in order, as `TreeValue.append` appends
        # them, but kept in parts until the node is done (`append_parts`): the chunks to join,
        # their kind, and the trailing bits. A child whose chunks can follow its parent's as
        # they are hands them over, so a value is joined once and not at every level.
        # `suspended` holds the ancestors left off at a non-terminal child.
        suspended: list[
            tuple[Iterator[DerivationTree], Optional[type], list[Any], list[int]]
        ] = []
        children = iter(self._children)
        kind: Optional[type] = None
        chunks: list[Any] = []
        bits: list[int] = []
        terminal = SymbolType.TERMINAL
        while True:
            for child in children:
                symbol = child._symbol
                if symbol._type is not terminal:
                    suspended.append((children, kind, chunks, bits))
                    children, kind, chunks, bits = iter(child._children), None, [], []
                    break
                leaf = symbol._value
                value = leaf._value
                value_kind = type(value)
                if (
                    (
                        value_kind is kind
                        or (kind is None and value_kind in (str, bytes))
                    )
                    and not leaf._trailing_bits
                    and not bits
                ):
                    chunks.append(value)
                    kind = value_kind
                else:
                    kind, bits = append_parts(
                        kind, chunks, bits, value, leaf._trailing_bits
                    )
            else:  # all children done
                if not suspended:
                    return TreeValue(
                        None if kind is None else kind().join(chunks),
                        trailing_bits=bits,
                        allow_empty=True,
                    )
                child_kind, child_chunks, child_bits = kind, chunks, bits
                children, kind, chunks, bits = suspended.pop()
                if (
                    child_kind is not None
                    and (kind is child_kind or kind is None)
                    and not child_bits
                    and not bits
                ):
                    chunks.extend(child_chunks)
                    kind = child_kind
                else:
                    kind, bits = append_parts(
                        kind,
                        chunks,
                        bits,
                        None if child_kind is None else child_kind().join(child_chunks),
                        child_bits,
                    )

    def to_value(self) -> str:
        value = self.value()
        if value.is_type(TreeValueType.EMPTY):
            return ""
        elif value.is_type(TreeValueType.TRAILING_BITS_ONLY):
            return "0b" + value.to_bits()
        elif value.is_type(TreeValueType.STRING):
            return str(value)
        elif value.is_type(TreeValueType.BYTES):
            return str(bytes(value))
        else:
            raise ValueError(f"Invalid value type: {value.type_}")

    def __eq__(self, other: Any) -> bool:
        if isinstance(other, DerivationTree):
            return hash(self) == hash(other)
        else:
            return self.value().__eq__(other)

    def parseable_from(self, other: Any) -> bool:
        """
        Check if an object of type other can be parsed into self, type-wise.

        :param other: The value to be parsed
        :return: True if an object of type other can be parsed into self, False otherwise
        """
        if isinstance(other, DerivationTree):
            return self.value().parseable_from(other.value())
        else:
            return self.value().parseable_from(other)

    def __ne__(self, other: Any) -> bool:
        return not self.__eq__(other)

    def __iter__(self) -> Iterator["DerivationTree"]:
        return iter(self._children)


class SliceTree(DerivationTree):
    def __init__(self, children: list[DerivationTree], read_only: bool = False) -> None:
        super().__init__(Slice(), children, read_only=read_only)
