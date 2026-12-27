from fandango.language.symbols.symbol import Symbol, SymbolType


class NonTerminal(Symbol):
    def __init__(self, symbol: str) -> None:
        assert isinstance(symbol, str)
        super().__init__(symbol, SymbolType.NON_TERMINAL)
        self._name: str = symbol

    def name(self) -> str:
        """
        Return the name of the non-terminal symbol.
        """
        return self._name

    def format_as_spec(self) -> str:
        return self.name()
