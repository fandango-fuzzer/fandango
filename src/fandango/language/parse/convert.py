# mypy: disable-error-code="no-untyped-call, no-untyped-def"

import ast
import hashlib
from collections.abc import Sequence
from io import UnsupportedOperation
from typing import Any, Optional, cast

from antlr4.InputStream import InputStream

from fandango.constraints.comparison import ComparisonConstraint
from fandango.constraints.conjunction import ConjunctionConstraint
from fandango.constraints.constraint import Constraint
from fandango.constraints.disjunct import DisjunctionConstraint
from fandango.constraints.exists import ExistsConstraint
from fandango.constraints.expression import ExpressionConstraint
from fandango.constraints.failing_tree import Comparison
from fandango.constraints.forall import ForallConstraint
from fandango.constraints.repetition_bounds import RepetitionBoundsConstraint
from fandango.constraints.soft import SoftValue
from fandango.errors import FandangoValueError
from fandango.language import NodeType, NonTerminalSearch
from fandango.language.grammar import FuzzingMode
from fandango.language.grammar.grammar import Grammar
from fandango.language.grammar.grammar_settings import GrammarSetting
from fandango.language.grammar.has_settings import HasSettings
from fandango.language.grammar.nodes.alternative import Alternative
from fandango.language.grammar.nodes.concatenation import Concatenation
from fandango.language.grammar.nodes.node import Node
from fandango.language.grammar.nodes.non_terminal import NonTerminalNode
from fandango.language.grammar.nodes.repetition import Option, Plus, Repetition, Star
from fandango.language.grammar.nodes.terminal import TerminalNode
from fandango.language.parser.FandangoParser import FandangoParser
from fandango.language.parser.FandangoParserVisitor import FandangoParserVisitor
from fandango.language.search import (
    AttributeSearch,
    DescendantAttributeSearch,
    ItemSearch,
    LengthSearch,
    RuleSearch,
    SelectiveSearch,
    StarSearch,
)
from fandango.language.symbols import NonTerminal, Terminal
from fandango.logger import LOGGER


class GrammarProcessor(FandangoParserVisitor):
    def __init__(
        self,
        grammar_settings: list[FandangoParser.Grammar_setting_contentContext],
        local_variables: Optional[dict[str, Any]] = None,
        global_variables: Optional[dict[str, Any]] = None,
        max_repetitions: int = 5,
    ):
        self.local_variables = local_variables
        self.global_variables = global_variables
        self.searches = SearchProcessor(Grammar.dummy())
        self.repetition_constraints: list[RepetitionBoundsConstraint] = list()
        self.seenParties = set[str]()
        self.additionalRules = dict[NonTerminal, Node]()
        self.max_repetitions = max_repetitions
        self._grammar_settings: Sequence[HasSettings] = [
            self.visitGrammar_setting_content(ctx) for ctx in grammar_settings
        ]

        # Per parsed file: the hash of its contents, and how many ids of each type it has
        self._content_hashes: dict[InputStream, str] = {}
        self._seen_ids: dict[tuple[InputStream, NodeType], int] = {}

    def _new_id(self, node_type: NodeType, ctx: Any) -> str:
        """
        A new id for a node of `node_type` written at `ctx`.

        It is made of the node type, a counter per file, and a hash of the file's
        contents. It thus only depends on the contents of the file the node is
        written in: not on how the file is named, and not on what includes it, how
        often, or what it is loaded with.
        """
        source: InputStream = ctx.start.getInputStream()
        if source not in self._content_hashes:
            # the hash needs to be stable across processes, so we use SHA256
            self._content_hashes[source] = hashlib.sha256(
                str(source).encode()
            ).hexdigest()[:16]
        count = self._seen_ids.get((source, node_type), 0) + 1
        self._seen_ids[(source, node_type)] = count
        return f"{node_type}:{count}_{self._content_hashes[source]}"

    def get_grammar(
        self,
        productions: list[FandangoParser.ProductionContext],
        prime: bool = True,
    ) -> Grammar:
        grammar = Grammar(
            grammar_settings=self._grammar_settings,
            local_variables=self.local_variables,
            global_variables=self.global_variables,
        )
        for production in productions:
            symbol = NonTerminal(production.nonterminal().getText())
            grammar[symbol] = self.visitAlternative(production.alternative())
            if grammar.has_generator(symbol):
                grammar.remove_generator(symbol)
            if production.expression():
                # Handle generator expressions
                expr, _, searches_map = self.searches.visit(production.expression())
                grammar.set_generator(symbol, ast.unparse(expr), searches_map)

                if not production.EXPR_ASSIGN():
                    LOGGER.warning(
                        f"{symbol.format_as_spec()}: Using '=' and '::' for generators is deprecated. Use ':=' instead."
                    )
            if production.SEMI_COLON():
                LOGGER.info(
                    f"{symbol.format_as_spec()}: A final ';' is not required in grammar rules."
                )

        grammar.rules.update(self.additionalRules)
        grammar.fuzzing_mode = (
            FuzzingMode.COMPLETE if len(self.seenParties) == 0 else FuzzingMode.IO
        )
        grammar.update_parser()
        if prime:
            grammar.prime()
        return grammar

    def visitGrammar_setting_content(
        self, ctx: FandangoParser.Grammar_setting_contentContext
    ) -> GrammarSetting:
        selector = ctx.grammar_selector().getText()
        unparsed_rules: list[FandangoParser.Grammar_ruleContext] = ctx.grammar_rule()
        rules = {
            rule.grammar_setting_key().getText(): rule.grammar_setting_value().getText()
            for rule in unparsed_rules
        }
        return GrammarSetting(selector, rules)

    def visitAlternative(self, ctx: FandangoParser.AlternativeContext) -> Node:
        nodes: list[Node] = [
            self.visitConcatenation(child) for child in ctx.concatenation()
        ]
        if len(nodes) == 1:
            return nodes[0]
        return Alternative(
            nodes,
            self._grammar_settings,
            self._new_id(NodeType.ALTERNATIVE, ctx),
        )

    def visitConcatenation(self, ctx: FandangoParser.ConcatenationContext):
        nodes = [self.visitOperator(child) for child in ctx.operator()]
        if len(nodes) == 1:
            return nodes[0]
        return Concatenation(
            nodes,
            self._grammar_settings,
            self._new_id(NodeType.CONCATENATION, ctx),
        )

    def visitKleene(self, ctx: FandangoParser.KleeneContext):
        return Star(
            self.visit(ctx.symbol()),
            self._grammar_settings,
            self._new_id(NodeType.STAR, ctx),
        )

    def visitPlus(self, ctx: FandangoParser.PlusContext):
        return Plus(
            self.visit(ctx.symbol()),
            self._grammar_settings,
            self._new_id(NodeType.PLUS, ctx),
        )

    def visitOption(self, ctx: FandangoParser.OptionContext):
        return Option(
            self.visit(ctx.symbol()),
            self._grammar_settings,
            self._new_id(NodeType.OPTION, ctx),
        )

    def visitRepeat(self, ctx: FandangoParser.RepeatContext):
        node = self.visitSymbol(ctx.symbol())
        nid = self._new_id(NodeType.REPETITION, ctx)
        min_ = None
        max_ = None
        if ctx.COMMA():
            bounds_index = 0
            started = False
            for child in ctx.getChildren():
                if child.getText() == "{":
                    started = True
                elif child.getText() == "}":
                    break
                elif started:
                    if child.getText() == ",":
                        bounds_index += 1
                    else:
                        search_bound = self.searches.visit(child)
                        if bounds_index == 0:
                            min_ = (
                                ast.unparse(search_bound[0]),
                                search_bound[1],
                                search_bound[2],
                            )
                        else:
                            max_ = (
                                ast.unparse(search_bound[0]),
                                search_bound[1],
                                search_bound[2],
                            )

            max_arg = None
            min_arg = 0
            require_constraint = False
            bounds_constraint = None
            if max_ is not None:
                if max_[0].isdigit():
                    max_arg = int(max_[0])
                else:
                    require_constraint = True
            else:
                max_ = (f"{self.max_repetitions}", [], {})

            if min_ is not None:
                if min_[0].isdigit():
                    min_arg = int(min_[0])
                else:
                    require_constraint = True
            else:
                min_ = (f"{min_arg}", [], {})
            if require_constraint:
                if min_arg == 0:
                    min_arg = 1
                if max_arg is not None and max_arg < min_arg:
                    max_arg = min_arg
            rep_node = Repetition(
                node, self._grammar_settings, nid, min_=min_arg, max_=max_arg
            )
            if require_constraint:
                bounds_constraint = RepetitionBoundsConstraint(
                    nid,
                    expr_data_min=min_,
                    expr_data_max=max_,
                    repetition_node=rep_node,
                    local_variables=self.local_variables,
                    global_variables=self.global_variables,
                )
                self.repetition_constraints.append(bounds_constraint)
            rep_node.bounds_constraint = bounds_constraint
            return rep_node
        reps_visit = self.searches.visit(ctx.expression(0))
        reps: tuple[str, list[NonTerminalSearch], dict[str, NonTerminalSearch]] = (
            ast.unparse(reps_visit[0]),
            *reps_visit[1:],
        )
        if reps[0].isdigit():
            return Repetition(
                node, self._grammar_settings, nid, int(reps[0]), int(reps[0])
            )
        else:
            rep_node = Repetition(node, self._grammar_settings, nid, min_=1)
            bounds_constraint = RepetitionBoundsConstraint(
                nid,
                expr_data_min=reps,
                expr_data_max=reps,
                repetition_node=rep_node,
                local_variables=self.local_variables,
                global_variables=self.global_variables,
            )
            self.repetition_constraints.append(bounds_constraint)
            rep_node.bounds_constraint = bounds_constraint

            return rep_node

    def visitPermutation(self, ctx: FandangoParser.PermutationContext):
        """All nodes in the permutation context. We generate all possible permutations of them using alternatives."""
        nodes = [self.visitSymbol(c) for c in ctx.symbol()]
        return self._node_permutation_tree(nodes, ctx)

    def _concat_two_nodes(
        self, first: Node, second: Node, ctx: FandangoParser.PermutationContext
    ) -> Node:
        return Concatenation(
            [first, second],
            self._grammar_settings,
            self._new_id(NodeType.CONCATENATION, ctx),
        )

    def _node_permutation_tree(
        self, nodes: list[Node], ctx: FandangoParser.PermutationContext
    ) -> Node:
        """Generate all possible permutations of the nodes in the list `nodes`."""
        if len(nodes) == 1:
            return nodes[0]
        branches: list[Node] = []
        for i, first in enumerate(nodes):
            remaining = nodes[:i] + nodes[i + 1 :]
            tail = self._node_permutation_tree(remaining, ctx)
            branches.append(self._concat_two_nodes(first, tail, ctx))
        return Alternative(
            branches,
            self._grammar_settings,
            self._new_id(NodeType.ALTERNATIVE, ctx),
            is_permutation=True,
        )

    def visitSymbol(self, ctx: FandangoParser.SymbolContext) -> Node:
        if ctx.nonterminal_right():
            return self.visitNonterminal_right(ctx.nonterminal_right())
        elif ctx.string():
            return TerminalNode(
                Terminal.from_symbol(ctx.string().getText()), self._grammar_settings
            )
        elif ctx.NUMBER():
            number = ctx.NUMBER().getText()
            if number not in ["0", "1"]:
                raise UnsupportedOperation(f"Unsupported bit spec: {number}")
            return TerminalNode(Terminal.from_number(number), self._grammar_settings)
        elif ctx.alternative():
            return self.visitAlternative(ctx.alternative())
        else:
            raise FandangoValueError(f"Unknown symbol: {ctx.getText()}")

    def visitNonterminal_right(
        self, ctx: FandangoParser.Nonterminal_rightContext
    ) -> Node:
        if ctx.identifier(1) is None:
            return NonTerminalNode(
                NonTerminal("<" + ctx.identifier(0).getText() + ">"),
                self._grammar_settings,
            )
        elif ctx.identifier(2) is None:
            self.seenParties.add(ctx.identifier(0).getText())
            return NonTerminalNode(
                NonTerminal("<" + ctx.identifier(1).getText() + ">"),
                self._grammar_settings,
                ctx.identifier(0).getText(),
                None,
            )
        else:
            self.seenParties.add(ctx.identifier(0).getText())
            self.seenParties.add(ctx.identifier(1).getText())
            return NonTerminalNode(
                NonTerminal("<" + ctx.identifier(2).getText() + ">"),
                self._grammar_settings,
                ctx.identifier(0).getText(),
                ctx.identifier(1).getText(),
            )


class ConstraintProcessor(FandangoParserVisitor):
    def __init__(
        self,
        grammar: Grammar,
        local_variables: Optional[dict[str, Any]] = None,
        global_variables: Optional[dict[str, Any]] = None,
        lazy: bool = False,
    ):
        self.searches = SearchProcessor(grammar)
        self.lazy = lazy
        self.local_variables = local_variables
        self.global_variables = global_variables

    def get_constraints(
        self, constraints: list[FandangoParser.ConstraintContext]
    ) -> list[Constraint | SoftValue]:
        return [self.visitConstraint(constraint) for constraint in constraints]
        # if len(constraints) == 1:
        #     return constraints[0]
        # else:
        #     return ConjunctionConstraint(
        #         constraints,
        #         local_variables=self.local_variables,
        #         global_variables=self.global_variables,
        #         lazy=self.lazy,
        #    )

    def visitConstraint(self, ctx: FandangoParser.ConstraintContext):
        LOGGER.debug(f"Visiting constraint: {ctx.getText()}")
        if (not ctx.WHERE()) and (not ctx.MINIMIZING()) and (not ctx.MAXIMIZING()):
            LOGGER.warning(
                f"{ctx.getText()}: Constraints should be prefixed with 'where'."
            )
        if (ctx.WHERE() or ctx.MINIMIZING() or ctx.MAXIMIZING()) and ctx.SEMI_COLON():
            LOGGER.info(
                f"{ctx.getText()}: A final ';' is not required with 'where', 'minimizing', 'maximizing'."
            )
        if ctx.implies():
            constraint = self.visitImplies(ctx.implies())
            return constraint
        elif ctx.MINIMIZING() or ctx.MAXIMIZING():
            expression_constraint = self.visitExpr(ctx.expr())
            optimization_goal = "min" if ctx.MINIMIZING() else "max"
            return SoftValue(
                optimization_goal,
                expression_constraint.expression,
                searches=expression_constraint.searches,
                local_variables=expression_constraint.local_variables,
                global_variables=expression_constraint.global_variables,
            )
        else:
            raise FandangoValueError(f"Unknown constraint: {ctx.getText()}")

    def visitImplies(self, ctx: FandangoParser.ImpliesContext):
        if ctx.ARROW():
            operands = ctx.getText().split("->")
            LOGGER.warning(
                f"{ctx.getText()}: Implication is deprecated. Use `not({operands[0]}) or {operands[1]}` instead."
            )
        return self.visitQuantifier(ctx.quantifier())

    def visitQuantifier(self, ctx: FandangoParser.QuantifierContext):
        if ctx.formula_disjunction():
            return self.visitFormula_disjunction(ctx.formula_disjunction())
        elif ctx.EXISTS() or ctx.FORALL():
            constraint = self.visitQuantifier(ctx.quantifier())
            bound = NonTerminal(ctx.nonterminal().getText())
            search = self.searches.visitDot_selection(ctx.dot_selection())[1][0]
            if ctx.EXISTS():
                return ExistsConstraint(
                    constraint,
                    bound,
                    search,
                    local_variables=self.local_variables,
                    global_variables=self.global_variables,
                    lazy=self.lazy,
                )
            elif ctx.FORALL():
                return ForallConstraint(
                    constraint,
                    bound,
                    search,
                    local_variables=self.local_variables,
                    global_variables=self.global_variables,
                    lazy=self.lazy,
                )
            else:
                raise FandangoValueError(f"Unknown quantifier: {ctx.getText()}")
        elif ctx.ANY() or ctx.ALL():
            constraint = self.visitQuantifier_in_line(ctx.quantifier_in_line())
            if ctx.nonterminal():
                bound = NonTerminal(ctx.nonterminal().getText())
            else:
                bound = ctx.identifier().getText()
            search = self.searches.visitStar_selection(ctx.star_selection())[1][0]
            if ctx.ANY():
                return ExistsConstraint(
                    constraint,
                    bound,
                    search,
                    local_variables=self.local_variables,
                    global_variables=self.global_variables,
                    lazy=self.lazy,
                )
            elif ctx.ALL():
                return ForallConstraint(
                    constraint,
                    bound,
                    search,
                    local_variables=self.local_variables,
                    global_variables=self.global_variables,
                    lazy=self.lazy,
                )
            else:
                raise FandangoValueError(f"Unknown quantifier: {ctx.getText()}")
        else:
            raise FandangoValueError(f"Unknown quantifier: {ctx.getText()}")

    def visitQuantifier_in_line(self, ctx: FandangoParser.Quantifier_in_lineContext):
        if ctx.formula_disjunction():
            return self.visitFormula_disjunction(ctx.formula_disjunction())
        elif ctx.ANY() or ctx.ALL():
            constraint = self.visitQuantifier_in_line(ctx.quantifier_in_line())
            if ctx.nonterminal():
                bound = NonTerminal(ctx.nonterminal().getText())
            else:
                bound = ctx.identifier().getText()
            search = self.searches.visitStar_selection(ctx.star_selection())[1][0]
            if ctx.ANY():
                return ExistsConstraint(
                    constraint,
                    bound,
                    search,
                    local_variables=self.local_variables,
                    global_variables=self.global_variables,
                    lazy=self.lazy,
                )
            elif ctx.ALL():
                return ForallConstraint(
                    constraint,
                    bound,
                    search,
                    local_variables=self.local_variables,
                    global_variables=self.global_variables,
                    lazy=self.lazy,
                )
            else:
                raise FandangoValueError(f"Unknown quantifier: {ctx.getText()}")
        else:
            raise FandangoValueError(f"Unknown quantifier: {ctx.getText()}")

    def visitFormula_disjunction(self, ctx: FandangoParser.Formula_disjunctionContext):
        constraints = [
            self.visitFormula_conjunction(constraint)
            for constraint in ctx.formula_conjunction()
        ]
        if len(constraints) == 1:
            return constraints[0]
        else:
            return DisjunctionConstraint(
                constraints,
                local_variables=self.local_variables,
                global_variables=self.global_variables,
                lazy=self.lazy,
            )

    def visitFormula_conjunction(self, ctx: FandangoParser.Formula_conjunctionContext):
        constraints = [
            self.visitFormula_atom(constraint) for constraint in ctx.formula_atom()
        ]
        if len(constraints) == 1:
            return constraints[0]
        else:
            return ConjunctionConstraint(
                constraints,
                local_variables=self.local_variables,
                global_variables=self.global_variables,
                lazy=self.lazy,
            )

    def visitFormula_atom(self, ctx: FandangoParser.Formula_atomContext):
        if ctx.quantifier_in_line():
            return self.visitQuantifier_in_line(ctx.quantifier_in_line())
        elif ctx.expr():
            return self.visitExpr(ctx.expr())
        elif ctx.formula_comparison():
            return self.visitFormula_comparison(ctx.formula_comparison())
        else:
            raise FandangoValueError(f"Unknown formula atom: {ctx.getText()}")

    def visitExpr(self, ctx: FandangoParser.ExprContext):
        if ctx.selector_length():
            expr, _, search_map = self.searches.visitSelector_length(
                ctx.selector_length()
            )
        elif ctx.IF():
            body, _, body_search_map = self.searches.visitInversion(ctx.inversion(0))
            test, _, test_search_map = self.searches.visitInversion(ctx.inversion(1))
            orelse, _, orelse_search_map = self.searches.visitInversion(
                ctx.inversion(2)
            )
            search_map = {**body_search_map, **test_search_map, **orelse_search_map}
            expr = ast.IfExp(test=test, body=body, orelse=orelse)
        elif ctx.inversion():
            expr, _, search_map = self.searches.visitInversion(ctx.inversion(0))
        else:
            raise FandangoValueError(f"Unknown expression: {ctx.getText()}")
        return ExpressionConstraint(
            ast.unparse(expr),
            searches=search_map,
            local_variables=self.local_variables,
            global_variables=self.global_variables,
        )

    def visitFormula_comparison(self, ctx: FandangoParser.Formula_comparisonContext):
        # Like Python, `a < b <= c` means `a < b and b <= c`
        operands = [self.searches.visitBitwise_or(o) for o in ctx.bitwise_or()]
        constraints: list[Constraint] = [
            ComparisonConstraint(
                self.visitFormula_comparison_operator(op),
                self._unparse_operand(left),
                self._unparse_operand(right),
                left_searches=left_map,
                right_searches=right_map,
                local_variables=self.local_variables,
                global_variables=self.global_variables,
            )
            for op, (left, _, left_map), (right, _, right_map) in zip(
                ctx.formula_comparison_operator(),
                operands,
                operands[1:],
                strict=False,
            )
        ]
        if len(constraints) == 1:
            return constraints[0]
        return ConjunctionConstraint(
            constraints,
            local_variables=self.local_variables,
            global_variables=self.global_variables,
            lazy=self.lazy,
        )

    @staticmethod
    def _unparse_operand(operand: ast.AST) -> str:
        """
        Unparse an operand of a comparison. `ast.unparse` drops the
        parentheses around it; put them back where the operand binds less
        tightly than a comparison, so that `(a > 1) == b` stays what it is.
        """
        text = ast.unparse(operand)
        if isinstance(
            operand, (ast.Compare, ast.BoolOp, ast.IfExp, ast.Lambda, ast.NamedExpr)
        ) or (isinstance(operand, ast.UnaryOp) and isinstance(operand.op, ast.Not)):
            return f"({text})"
        return text

    def visitFormula_comparison_operator(
        self, ctx: FandangoParser.Formula_comparison_operatorContext
    ) -> Comparison:
        if ctx.LESS_THAN():
            return Comparison.LESS
        elif ctx.GREATER_THAN():
            return Comparison.GREATER
        elif ctx.EQUALS():
            return Comparison.EQUAL
        elif ctx.GT_EQ():
            return Comparison.GREATER_EQUAL
        elif ctx.LT_EQ():
            return Comparison.LESS_EQUAL
        elif ctx.NOT_EQ_1() or ctx.NOT_EQ_2():
            return Comparison.NOT_EQUAL
        raise UnsupportedOperation(f"Unknown operator in {ctx.getText()}")


class SearchProcessor(FandangoParserVisitor):
    def __init__(self, grammar: Grammar):
        self.identifier_id = 0
        self.grammar = grammar

    def defaultResult(
        self,
    ) -> tuple[
        ast.AST | list[ast.AST], list[AttributeSearch], dict[str, AttributeSearch]
    ]:
        return [], [], {}

    # noinspection PyPep8Naming
    def aggregateResult(self, aggregate, nextResult):
        tree_aggregate, searches_aggregate, search_map_aggregate = aggregate
        tree_next, searches_next, search_map_next = nextResult
        searches = searches_aggregate + searches_next
        search_map = {**search_map_aggregate, **search_map_next}
        if isinstance(tree_aggregate, list):
            if isinstance(tree_next, list):
                tree = tree_aggregate + tree_next
            else:
                tree = tree_aggregate + [tree_next]
        elif isinstance(tree_next, list):
            tree = [tree_aggregate] + tree_next
        else:
            tree = [tree_aggregate, tree_next]
        return tree, searches, search_map

    def get_new_identifier(self):
        identifier = f"___fandango_{id(self)}_{self.identifier_id}___"
        self.identifier_id += 1
        return identifier

    def visitRs_pairs(self, ctx: FandangoParser.Rs_pairsContext):
        symbols = list()
        slices = list()
        for child in ctx.rs_pair():
            sym, items = self.visitRs_pair(child)
            symbols.append(sym)
            slices.append(items)
        return symbols, slices

    def visitRs_pair(self, ctx: FandangoParser.Rs_pairContext):
        symbol = (
            NonTerminal(ctx.nonterminal().getText()),
            False if ctx.STAR() else True,
        )
        if ctx.rs_slice():
            return symbol, self.visitRs_slice(ctx.rs_slice())
        return symbol, None

    def visitRs_slice(self, ctx: FandangoParser.Rs_sliceContext):
        if ctx.COLON():
            return slice(
                int(ctx.NUMBER(0).getText()) if ctx.NUMBER(0) else None,
                int(ctx.NUMBER(1).getText()) if ctx.NUMBER(1) else None,
                int(ctx.NUMBER(2).getText()) if ctx.NUMBER(2) else None,
            )
        else:
            return int(ctx.NUMBER(0).getText())

    def visitRs_slices(self, ctx: FandangoParser.Rs_slicesContext):
        return [self.visitRs_slice(child) for child in ctx.rs_slice()]

    def visitBase_selection(self, ctx: FandangoParser.Base_selectionContext):
        if ctx.nonterminal():
            return RuleSearch(NonTerminal(ctx.nonterminal().getText()))
        elif ctx.dot_selection():
            return self.get_attribute_searches(ctx.dot_selection())
        else:
            raise FandangoValueError(f"Unknown base selection: {ctx.getText()}")

    def transform_selection(self, ctx: FandangoParser.SelectionContext):
        base = self.visitBase_selection(ctx.base_selection())
        if ctx.rs_pairs():
            symbols, slices = self.visitRs_pairs(ctx.rs_pairs())
            return SelectiveSearch(base, symbols, slices)
        elif ctx.rs_slices():
            return ItemSearch(base, self.visitRs_slices(ctx.rs_slices()))
        return base

    def get_attribute_searches(self, ctx: FandangoParser.Dot_selectionContext):
        search = self.transform_selection(ctx.selection())

        if ctx.DOT():
            return AttributeSearch(
                self.get_attribute_searches(ctx.dot_selection()), search
            )
        elif ctx.DOTDOT():
            return DescendantAttributeSearch(
                self.get_attribute_searches(ctx.dot_selection()), search
            )
        else:
            return search

    def visitSelector_length(self, ctx: FandangoParser.Selector_lengthContext):
        if ctx.OR_OP():
            tree, searches, search_map = self.visitDot_selection(ctx.dot_selection())
            search_map[tree.id] = LengthSearch(searches[0])
        elif ctx.LEN():
            tree, searches, search_map = self.visitStar_selection(ctx.star_selection())
            search_map[tree.id] = LengthSearch(searches[0])
        else:
            tree, searches, search_map = self.visitStar_selection_or_dot_selection(
                ctx.star_selection_or_dot_selection()
            )
        return tree, searches, search_map

    def visitStar_selection_or_dot_selection(
        self, ctx: FandangoParser.Star_selection_or_dot_selectionContext
    ):
        if ctx.star_selection():
            return self.visitStar_selection(ctx.star_selection())
        elif ctx.dot_selection():
            return self.visitDot_selection(ctx.dot_selection())
        else:
            raise FandangoValueError(f"Unknown selection: {ctx.getText()}")

    def visitStar_selection(self, ctx: FandangoParser.Star_selectionContext):
        identifier = self.get_new_identifier()
        base = self.get_attribute_searches(ctx.dot_selection())
        search: NonTerminalSearch
        if ctx.STAR():
            search = StarSearch(base)
        elif ctx.POWER():
            raise NotImplementedError(
                "Population wide constraints are no longer supported."
            )
        else:
            raise FandangoValueError(f"Unknown star selection: {ctx.getText()}")
        return ast.Name(id=identifier), [search], {identifier: search}

    def visitDot_selection(self, ctx: FandangoParser.Dot_selectionContext):
        identifier = self.get_new_identifier()
        search = self.get_attribute_searches(ctx)
        return ast.Name(id=identifier), [search], {identifier: search}

    def visitExpression(self, ctx: FandangoParser.ExpressionContext):
        if ctx.IF():
            then_ast, then_searches, then_map = self.visitDisjunction(
                ctx.disjunction(0)
            )
            test_ast, test_searches, test_map = self.visitDisjunction(
                ctx.disjunction(1)
            )
            else_ast, else_searches, else_map = self.visitExpression(ctx.expression())
            return (
                ast.IfExp(
                    test=test_ast,
                    body=then_ast,
                    orelse=else_ast,
                ),
                then_searches + test_searches + else_searches,
                {**then_map, **test_map, **else_map},
            )
        elif ctx.disjunction():
            return self.visitDisjunction(ctx.disjunction(0))
        else:
            return self.visitLambdef(ctx.lambdef())

    def visitExpr(self, ctx: FandangoParser.ExprContext):
        # A conditional operand of a constraint comparison (`<a> == x if <b> else y`):
        # the default child aggregation would drop the `if`/`else` keywords.
        if ctx.IF():
            then_ast, then_searches, then_map = self.visitInversion(ctx.inversion(0))
            test_ast, test_searches, test_map = self.visitInversion(ctx.inversion(1))
            else_ast, else_searches, else_map = self.visitInversion(ctx.inversion(2))
            return (
                ast.IfExp(test=test_ast, body=then_ast, orelse=else_ast),
                then_searches + test_searches + else_searches,
                {**then_map, **test_map, **else_map},
            )
        return self.visitChildren(ctx)

    def visitDisjunction(self, ctx: FandangoParser.DisjunctionContext):
        if ctx.OR():
            trees, searches, search_map = self.visitChildren(ctx)
            return (
                ast.BoolOp(
                    op=ast.Or(),
                    values=trees,
                ),
                searches,
                search_map,
            )
        return self.visitConjunction(ctx.conjunction(0))

    def visitConjunction(self, ctx: FandangoParser.ConjunctionContext):
        if ctx.AND():
            trees, searches, search_map = self.visitChildren(ctx)
            return (
                ast.BoolOp(
                    op=ast.And(),
                    values=trees,
                ),
                searches,
                search_map,
            )
        return self.visitInversion(ctx.inversion(0))

    def _visit_unary_op(self, ctx, op):
        trees, searches, search_map = self.visitChildren(ctx)
        return (
            ast.UnaryOp(
                op=op,
                operand=trees[0],
            ),
            searches,
            search_map,
        )

    def visitInversion(self, ctx: FandangoParser.InversionContext):
        if ctx.NOT():
            return self._visit_unary_op(ctx, ast.Not())
        return self.visitComparison(ctx.comparison())

    def visitComparison(self, ctx: FandangoParser.ComparisonContext):
        if ctx.compare_op_bitwise_or_pair():
            left, searches, search_map = self.visitBitwise_or(ctx.bitwise_or())
            operators = list()
            trees = list()
            for comparison in ctx.compare_op_bitwise_or_pair():
                operator, result = self.visitCompare_op_bitwise_or_pair(comparison)
                r_tree, r_searches, r_search_map = result
                operators.append(operator)
                trees.append(r_tree)
                searches.extend(r_searches)
                search_map.update(r_search_map)
            return (
                ast.Compare(
                    left=left,
                    ops=operators,
                    comparators=trees,
                ),
                searches,
                search_map,
            )
        return self.visitBitwise_or(ctx.bitwise_or())

    def visitCompare_op_bitwise_or_pair(
        self, ctx: FandangoParser.Compare_op_bitwise_or_pairContext
    ):
        return self.visit(ctx.children[0])

    def visitEq_bitwise_or(self, ctx: FandangoParser.Eq_bitwise_orContext):
        return ast.Eq(), self.visitBitwise_or(ctx.bitwise_or())

    def visitNoteq_bitwise_or(self, ctx: FandangoParser.Noteq_bitwise_orContext):
        return ast.NotEq(), self.visitBitwise_or(ctx.bitwise_or())

    def visitLte_bitwise_or(self, ctx: FandangoParser.Lte_bitwise_orContext):
        return ast.LtE(), self.visitBitwise_or(ctx.bitwise_or())

    def visitGte_bitwise_or(self, ctx: FandangoParser.Gte_bitwise_orContext):
        return ast.GtE(), self.visitBitwise_or(ctx.bitwise_or())

    def visitLt_bitwise_or(self, ctx: FandangoParser.Lt_bitwise_orContext):
        return ast.Lt(), self.visitBitwise_or(ctx.bitwise_or())

    def visitGt_bitwise_or(self, ctx: FandangoParser.Gt_bitwise_orContext):
        return ast.Gt(), self.visitBitwise_or(ctx.bitwise_or())

    def visitNotin_bitwise_or(self, ctx: FandangoParser.Notin_bitwise_orContext):
        return ast.NotIn(), self.visitBitwise_or(ctx.bitwise_or())

    def visitIn_bitwise_or(self, ctx: FandangoParser.In_bitwise_orContext):
        return ast.In(), self.visitBitwise_or(ctx.bitwise_or())

    def visitIs_bitwise_or(self, ctx: FandangoParser.Is_bitwise_orContext):
        return ast.Is(), self.visitBitwise_or(ctx.bitwise_or())

    def visitIsnot_bitwise_or(self, ctx: FandangoParser.Isnot_bitwise_orContext):
        return ast.IsNot(), self.visitBitwise_or(ctx.bitwise_or())

    def _visit_bin_op(self, ctx, op):
        trees, searches, search_map = self.visitChildren(ctx)
        return (
            ast.BinOp(
                left=trees[0],
                op=op,
                right=trees[1],
            ),
            searches,
            search_map,
        )

    def visitBitwise_or(self, ctx: FandangoParser.Bitwise_orContext):
        if ctx.bitwise_or():
            return self._visit_bin_op(ctx, ast.BitOr())
        return self.visitBitwise_xor(ctx.bitwise_xor())

    def visitBitwise_xor(self, ctx: FandangoParser.Bitwise_xorContext):
        if ctx.bitwise_xor():
            return self._visit_bin_op(ctx, ast.BitXor())
        return self.visitBitwise_and(ctx.bitwise_and())

    def visitBitwise_and(self, ctx: FandangoParser.Bitwise_andContext):
        if ctx.bitwise_and():
            return self._visit_bin_op(ctx, ast.BitAnd())
        return self.visitShift_expr(ctx.shift_expr())

    def visitShift_expr(self, ctx: FandangoParser.Shift_exprContext):
        if ctx.LEFT_SHIFT():
            return self._visit_bin_op(ctx, ast.LShift())
        elif ctx.RIGHT_SHIFT():
            return self._visit_bin_op(ctx, ast.RShift())
        return self.visitSum(ctx.sum_())

    def visitSum(self, ctx: FandangoParser.SumContext):
        if ctx.ADD():
            return self._visit_bin_op(ctx, ast.Add())
        elif ctx.MINUS():
            return self._visit_bin_op(ctx, ast.Sub())
        return self.visitTerm(ctx.term())

    def visitTerm(self, ctx: FandangoParser.TermContext):
        if ctx.STAR():
            return self._visit_bin_op(ctx, ast.Mult())
        elif ctx.DIV():
            return self._visit_bin_op(ctx, ast.Div())
        elif ctx.IDIV():
            return self._visit_bin_op(ctx, ast.FloorDiv())
        elif ctx.MOD():
            return self._visit_bin_op(ctx, ast.Mod())
        elif ctx.AT():
            return self._visit_bin_op(ctx, ast.MatMult())
        return self.visitFactor(ctx.factor())

    def visitFactor(self, ctx: FandangoParser.FactorContext):
        if ctx.ADD():
            return self._visit_unary_op(ctx, ast.UAdd())
        elif ctx.MINUS():
            return self._visit_unary_op(ctx, ast.USub())
        elif ctx.NOT_OP():
            return self._visit_unary_op(ctx, ast.Invert())
        return self.visitPower(ctx.power())

    def visitPower(self, ctx: FandangoParser.PowerContext):
        if ctx.factor():
            return self._visit_bin_op(ctx, ast.Pow())
        return self.visitAwait_primary(ctx.await_primary())

    def visitAwait_primary(self, ctx: FandangoParser.Await_primaryContext):
        if ctx.AWAIT():
            tree, searches, search_map = self.visitPrimary(ctx.primary())
            return ast.Await(value=tree), searches, search_map
        return self.visitPrimary(ctx.primary())

    def visitPrimary(self, ctx: FandangoParser.PrimaryContext):
        if ctx.identifier():
            tree, searches, search_map = self.visitPrimary(ctx.primary())
            return (
                ast.Attribute(value=tree, attr=ctx.identifier().getText()),
                searches,
                search_map,
            )
        elif ctx.genexp():
            tree, searches, search_map = self.visitPrimary(ctx.primary())
            gen_tree, gen_searches, gen_search_map = self.visitGenexp(ctx.genexp())
            return (
                ast.Call(func=tree, args=[gen_tree], keywords=[]),
                searches + gen_searches,
                {**search_map, **gen_search_map},
            )
        elif ctx.OPEN_PAREN():
            tree, searches, search_map = self.visitPrimary(ctx.primary())
            args, keywords = list(), list()
            if ctx.arguments():
                args_trees, args_searches, args_search_map = self.visitArguments(
                    ctx.arguments()
                )
                searches.extend(args_searches)
                search_map.update(args_search_map)
                for arg in args_trees:
                    if isinstance(arg, ast.keyword):
                        keywords.append(arg)
                    else:
                        args.append(arg)
            return (
                ast.Call(func=tree, args=args, keywords=keywords),
                searches,
                search_map,
            )
        elif ctx.slices():
            tree, searches, search_map = self.visitPrimary(ctx.primary())
            return self._process_slices(ctx.slices(), tree, searches, search_map)
        elif ctx.atom():
            return self.visitAtom(ctx.atom())
        else:
            raise FandangoValueError(f"Unsupported atom {ctx.getText()}")

    def _process_slices(self, slices, tree, searches, search_map):
        slice_trees, slice_searches, slice_search_map = self.visitSlices(slices)
        if isinstance(slice_trees, list):
            if len(slice_trees) == 1:
                slice_trees = slice_trees[0]
            else:
                slice_trees = ast.Tuple(elts=slice_trees)
        return (
            ast.Subscript(value=tree, slice=slice_trees),
            searches + slice_searches,
            {**search_map, **slice_search_map},
        )

    def visitAtom(self, ctx: FandangoParser.AtomContext):
        if ctx.identifier():
            return ast.Name(id=ctx.identifier().getText()), [], {}
        elif ctx.TRUE():
            return ast.Constant(value=True), [], {}
        elif ctx.FALSE():
            return ast.Constant(value=False), [], {}
        elif ctx.NONE():
            return ast.Constant(value=None), [], {}
        elif ctx.strings():
            return self.visitStrings(ctx.strings())
        elif ctx.NUMBER():
            # for some reason mypy expects ast.parse to return AST, but in fact, ast.Expression is returned
            # so we cast to ast.Expression
            ast_ = cast(ast.Expression, ast.parse(ctx.NUMBER().getText(), mode="eval"))
            return ast_.body, [], {}
        elif ctx.tuple_():
            return self.visitTuple(ctx.tuple_())
        elif ctx.group():
            return self.visitGroup(ctx.group())
        elif ctx.genexp():
            return self.visitGenexp(ctx.genexp())
        elif ctx.list_():
            return self.visitList(ctx.list_())
        elif ctx.listcomp():
            return self.visitListcomp(ctx.listcomp())
        elif ctx.dict_():
            return self.visitDict(ctx.dict_())
        elif ctx.dictcomp():
            return self.visitDictcomp(ctx.dictcomp())
        elif ctx.set_():
            return self.visitSet(ctx.set_())
        elif ctx.setcomp():
            return self.visitSetcomp(ctx.setcomp())
        elif ctx.ELLIPSIS():
            return ast.Constant(value=Ellipsis), [], {}
        elif ctx.selector_length():
            return self.visitSelector_length(ctx.selector_length())
        else:
            raise FandangoValueError(f"Unsupported atom {ctx.getText()}")

    def visitKwarg_or_starred(self, ctx: FandangoParser.Kwarg_or_starredContext):
        if ctx.ASSIGN():
            tree, searches, search_map = self.visitExpression(ctx.expression())
            return (
                ast.keyword(arg=ctx.identifier().getText(), value=tree),
                searches,
                search_map,
            )
        else:
            return self.visitStarred_expression(ctx.starred_expression())

    def visitKwarg_or_double_starred(
        self, ctx: FandangoParser.Kwarg_or_double_starredContext
    ):
        tree, searches, search_map = self.visitExpression(ctx.expression())
        arg = None
        if ctx.ASSIGN():
            arg = ctx.identifier().getText()
        return (
            ast.keyword(arg=arg, value=tree),
            searches,
            search_map,
        )

    def visitStarred_expression(self, ctx: FandangoParser.Starred_expressionContext):
        tree, searches, search_map = self.visitExpression(ctx.expression())
        return ast.Starred(value=tree), searches, search_map

    def visitAssignment_expression(
        self, ctx: FandangoParser.Assignment_expressionContext
    ):
        raise UnsupportedOperation(
            f"Assignment expressions are currently not supported: {ctx.getText()}"
        )

    def visitSlice(self, ctx: FandangoParser.SliceContext):
        if ctx.COLON():
            slices = [None, None, None]
            slice_count = 0
            searches = list()
            search_map = dict()
            for child in ctx.getChildren():
                if child.getText() == ":":
                    slice_count += 1
                else:
                    slice_tree, slice_searches, slice_search_map = self.visit(child)
                    slices[slice_count] = slice_tree
                    searches.extend(slice_searches)
                    search_map.update(slice_search_map)
            lower, upper, step = slices
            return (
                ast.Slice(
                    lower=lower,
                    upper=upper,
                    step=step,
                    lineno=0,
                    end_lineno=0,
                    col_offset=0,
                    end_col_offset=0,
                ),
                searches,
                search_map,
            )
        else:
            return self.visitNamed_expression(ctx.named_expression())

    def visitStrings(self, ctx: FandangoParser.StringsContext):
        trees, searches, search_map = self.visitChildren(ctx)
        if len(trees) == 1 and isinstance(trees[0], ast.Constant):
            return trees[0], searches, search_map
        return ast.JoinedStr(values=trees), searches, search_map

    def visitString(self, ctx: FandangoParser.StringContext):
        if ctx.STRING():
            value = Terminal.clean(ctx.STRING().getText())
        else:
            raise FandangoValueError(f"Unsupported string: {ctx.getText()}")
        return ast.Constant(value=value), [], {}

    def visitFstring(self, ctx: FandangoParser.FstringContext):
        trees: list[ast.expr]
        searches: list[AttributeSearch]
        search_map: dict[str, AttributeSearch]
        trees, searches, search_map = [], [], {}
        if ctx.FSTRING_START_QUOTE():
            for child in ctx.fstring_middle_no_quote():
                trees, searches, search_map = self.aggregateResult(
                    (trees, searches, search_map),
                    self.visitFstring_middle_no_quote(child),
                )
        elif ctx.FSTRING_START_SINGLE_QUOTE():
            for child in ctx.fstring_middle_no_single_quote():
                trees, searches, search_map = self.aggregateResult(
                    (trees, searches, search_map),
                    self.visitFstring_middle_no_single_quote(child),
                )
        elif ctx.FSTRING_START_TRIPLE_QUOTE():
            for child in ctx.fstring_middle_breaks_no_triple_quote():
                trees, searches, search_map = self.aggregateResult(
                    (trees, searches, search_map),
                    self.visitFstring_middle_breaks_no_triple_quote(child),
                )
        elif ctx.FSTRING_START_TRIPLE_SINGLE_QUOTE():
            for child in ctx.fstring_middle_breaks_no_triple_single_quote():
                trees, searches, search_map = self.aggregateResult(
                    (trees, searches, search_map),
                    self.visitFstring_middle_breaks_no_triple_single_quote(child),
                )
        else:
            raise FandangoValueError(f"Unsupported f-string: {ctx.getText()}")
        # noinspection PyUnreachableCode
        return ast.JoinedStr(values=trees), searches, search_map

    def visitFstring_middle_no_quote(
        self, ctx: FandangoParser.Fstring_middle_no_quoteContext
    ):
        if ctx.fstring_replacement_field():
            return self.visitFstring_replacement_field(ctx.fstring_replacement_field())
        else:
            return ast.Constant(value=ctx.getText()), [], {}

    def visitFstring_middle_no_single_quote(
        self, ctx: FandangoParser.Fstring_middle_no_single_quoteContext
    ):
        if ctx.fstring_replacement_field():
            return self.visitFstring_replacement_field(ctx.fstring_replacement_field())
        else:
            return ast.Constant(value=ctx.getText()), [], {}

    def visitFstring_middle_breaks_no_triple_quote(
        self, ctx: FandangoParser.Fstring_middle_breaks_no_triple_quoteContext
    ):
        if ctx.fstring_replacement_field():
            return self.visitFstring_replacement_field(ctx.fstring_replacement_field())
        else:
            return ast.Constant(value=ctx.getText()), [], {}

    def visitFstring_middle_breaks_no_triple_single_quote(
        self, ctx: FandangoParser.Fstring_middle_breaks_no_triple_single_quoteContext
    ):
        if ctx.fstring_replacement_field():
            return self.visitFstring_replacement_field(ctx.fstring_replacement_field())
        else:
            return ast.Constant(value=ctx.getText()), [], {}

    def visitFstring_replacement_field(
        self, ctx: FandangoParser.Fstring_replacement_fieldContext
    ):
        if ctx.yield_expr():
            tree, searches, search_map = self.visitYield_expr(ctx.yield_expr())
        elif ctx.star_expressions():
            tree, searches, search_map = self.visitStar_expressions(
                ctx.star_expressions()
            )
        else:
            raise FandangoValueError(f"Unsupported f-string: {ctx.getText()}")
        if ctx.fstring_conversion():
            conversion = ord(ctx.fstring_conversion().identifier().getText())
        else:
            conversion = -1
        if ctx.fstring_full_format_spec():
            format_spec, spec_searches, spec_search_map = (
                self.visitFstring_full_format_spec(ctx.fstring_full_format_spec())
            )
            searches.extend(spec_searches)
            search_map.update(spec_search_map)
        else:
            format_spec = None
        return (
            ast.FormattedValue(
                value=tree,
                conversion=conversion,
                format_spec=format_spec,
            ),
            searches,
            search_map,
        )

    def visitFstring_full_format_spec(
        self, ctx: FandangoParser.Fstring_full_format_specContext
    ):
        trees: list[ast.expr] = []
        searches: list[AttributeSearch] = []
        search_map: dict[str, AttributeSearch] = {}
        trees, searches, search_map = [], [], {}
        for child in ctx.fstring_format_spec():
            trees, searches, search_map = self.aggregateResult(
                (trees, searches, search_map),
                self.visitFstring_format_spec(child),
            )
        return ast.JoinedStr(values=trees), searches, search_map

    def visitFstring_format_spec(self, ctx: FandangoParser.Fstring_format_specContext):
        if ctx.fstring_replacement_field():
            return self.visitFstring_replacement_field(ctx.fstring_replacement_field())
        elif ctx.fstring_middle():
            return ast.Constant(value=ctx.getText()), [], {}
        else:
            raise FandangoValueError(
                f"Unsupported f-string format spec: {ctx.getText()}"
            )

    def visitTuple(self, ctx: FandangoParser.TupleContext):
        trees, searches, search_map = self.visitChildren(ctx)
        return ast.Tuple(elts=trees), searches, search_map

    def visitList(self, ctx: FandangoParser.ListContext):
        trees, searches, search_map = self.visitChildren(ctx)
        return ast.List(elts=trees), searches, search_map

    def visitSet(self, ctx: FandangoParser.SetContext):
        trees, searches, search_map = self.visitChildren(ctx)
        return ast.Set(elts=trees), searches, search_map

    def visitDict(self, ctx: FandangoParser.DictContext):
        keys: list[Optional[ast.expr]] = list()
        values: list[ast.expr] = list()
        if ctx.double_starred_kvpairs():
            kvpairs, searches, search_map = self.visitDouble_starred_kvpairs(
                ctx.double_starred_kvpairs()
            )
            keys_, values_ = zip(*kvpairs, strict=True)
            keys.extend(keys_)
            values.extend(values_)
        else:
            searches, search_map = [], {}
        return ast.Dict(keys=keys, values=values), searches, search_map

    def visitDouble_starred_kvpair(
        self, ctx: FandangoParser.Double_starred_kvpairContext
    ):
        if ctx.POWER():
            tree, searches, search_map = self.visitBitwise_or(ctx.bitwise_or())
            return (None, tree), searches, search_map
        else:
            return self.visitKvpair(ctx.kvpair())

    def visitKvpair(self, ctx: FandangoParser.KvpairContext):
        key, key_searches, key_search_map = self.visitExpression(ctx.expression(0))
        value, value_searches, value_search_map = self.visitExpression(
            ctx.expression(1)
        )
        return (
            (key, value),
            key_searches + value_searches,
            {**key_search_map, **value_search_map},
        )

    def visitGroup(self, ctx: FandangoParser.GroupContext):
        if ctx.yield_expr():
            return self.visitYield_expr(ctx.yield_expr())
        else:
            return self.visitNamed_expression(ctx.named_expression())

    def visitYield_expr(self, ctx: FandangoParser.Yield_exprContext):
        if ctx.FROM():
            tree, searches, search_map = self.visitExpression(ctx.expression())
            return ast.YieldFrom(value=tree), searches, search_map
        else:
            if ctx.star_expressions():
                tree, searches, search_map = self.visitStar_expressions(
                    ctx.star_expressions()
                )
                return ast.Yield(value=tree), searches, search_map
            else:
                return ast.Yield(value=None), [], {}

    def visitNamed_expression(self, ctx: FandangoParser.Named_expressionContext):
        if ctx.expression():
            return self.visitExpression(ctx.expression())
        else:
            return self.visitAssignment_expression(ctx.assignment_expression())

    def visitGenexp(self, ctx: FandangoParser.GenexpContext):
        if ctx.expression():
            tree, searches, search_map = self.visitExpression(ctx.expression())
        else:
            tree, searches, search_map = self.visitAssignment_expression(
                ctx.assignment_expression()
            )
        generators, gen_searches, gen_search_map = self.visitFor_if_clauses(
            ctx.for_if_clauses()
        )
        return (
            ast.GeneratorExp(elt=tree, generators=generators),
            searches + gen_searches,
            {**search_map, **gen_search_map},
        )

    def visitListcomp(self, ctx: FandangoParser.ListcompContext):
        tree, searches, search_map = self.visitNamed_expression(ctx.named_expression())
        generators, gen_searches, gen_search_map = self.visitFor_if_clauses(
            ctx.for_if_clauses()
        )
        return (
            ast.ListComp(elt=tree, generators=generators),
            searches + gen_searches,
            {**search_map, **gen_search_map},
        )

    def visitSetcomp(self, ctx: FandangoParser.SetcompContext):
        tree, searches, search_map = self.visitNamed_expression(ctx.named_expression())
        generators, gen_searches, gen_search_map = self.visitFor_if_clauses(
            ctx.for_if_clauses()
        )
        return (
            ast.SetComp(elt=tree, generators=generators),
            searches + gen_searches,
            {**search_map, **gen_search_map},
        )

    def visitDictcomp(self, ctx: FandangoParser.DictcompContext):
        tree, searches, search_map = self.visitKvpair(ctx.kvpair())
        key, value = tree
        generators, gen_searches, gen_search_map = self.visitFor_if_clauses(
            ctx.for_if_clauses()
        )
        return (
            ast.DictComp(key=key, value=value, generators=generators),
            searches + gen_searches,
            {**search_map, **gen_search_map},
        )

    def visitArguments(self, ctx: FandangoParser.ArgumentsContext):
        return self.visitArgs(ctx.args())

    def visitArgs(self, ctx: FandangoParser.ArgsContext):
        if ctx.kwargs() and not ctx.arg():
            return self.visitKwargs(ctx.kwargs())

        # result: tuple[
        #     list[ast.Name], list[NonTerminalSearch], dict[str, NonTerminalSearch]
        # ] = (
        #     list(),
        #     list(),
        #     dict(),
        # )
        result: tuple[
            list[str], list[NonTerminalSearch], dict[str, NonTerminalSearch]
        ] = (list(), list(), dict())
        for arg in ctx.arg():
            result = self.aggregateResult(result, self.visitArg(arg))
        if ctx.kwargs():
            result = self.aggregateResult(result, self.visitKwargs(ctx.kwargs()))
        return result

    def visitArg(self, ctx: FandangoParser.ArgContext):
        if ctx.star_selection():
            return self.visitStar_selection(ctx.star_selection())
        elif ctx.starred_expression():
            return self.visitStarred_expression(ctx.starred_expression())
        elif ctx.assignment_expression():
            return self.visitAssignment_expression(ctx.assignment_expression())
        elif ctx.expression():
            return self.visitExpression(ctx.expression())
        else:
            raise FandangoValueError(f"Unknown argument: {ctx.getText()}")

    def visitKwargs(self, ctx: FandangoParser.KwargsContext):
        result: tuple[
            list[ast.keyword], list[NonTerminalSearch], dict[str, NonTerminalSearch]
        ] = (list(), list(), dict())

        for kwarg in ctx.kwarg_or_starred():
            result = self.aggregateResult(result, self.visitKwarg_or_starred(kwarg))
        for kwarg in ctx.kwarg_or_double_starred():
            result = self.aggregateResult(
                result, self.visitKwarg_or_double_starred(kwarg)
            )

        return result

    def visitFor_if_clauses(self, ctx: FandangoParser.For_if_clausesContext):
        result: tuple[
            list[ast.comprehension],
            list[NonTerminalSearch],
            dict[str, NonTerminalSearch],
        ] = (
            list(),
            list(),
            dict(),
        )
        for clause in ctx.for_if_clause():
            result = self.aggregateResult(result, self.visitFor_if_clause(clause))
        return result

    def visitFor_if_clause(self, ctx: FandangoParser.For_if_clauseContext):
        is_async = True if ctx.ASYNC() else False  # needed for None check
        target, target_searches, target_search_map = self.visitStar_targets(
            ctx.star_targets()
        )
        iter_, iter_searches, iter_search_map = self.visitDisjunction(
            ctx.disjunction(0)
        )
        searches = target_searches + iter_searches
        search_map = {**target_search_map, **iter_search_map}
        ifs = list()
        for disjunction in ctx.disjunction()[1:]:
            if_, if_searches, if_search_map = self.visitDisjunction(disjunction)
            ifs.append(if_)
            searches.extend(if_searches)
            search_map.update(if_search_map)
        return (
            ast.comprehension(
                target=target,
                iter=iter_,
                ifs=ifs,
                is_async=is_async,
            ),
            searches,
            search_map,
        )

    def visitStar_targets(self, ctx: FandangoParser.Star_targetsContext):
        targets, searches, search_map = self.visitChildren(ctx)
        if isinstance(targets, list):
            if len(targets) == 1:
                target = targets[0]
            else:
                target = ast.Tuple(elts=targets)
        else:
            target = targets
        return target, searches, search_map

    def visitStar_targets_list_seq(
        self, ctx: FandangoParser.Star_targets_list_seqContext
    ):
        targets, searches, search_map = self.visitChildren(ctx)
        if not isinstance(targets, list):
            targets = [targets]
        return ast.List(
            elts=targets,
        )

    def visitStar_targets_tuple_seq(
        self, ctx: FandangoParser.Star_targets_tuple_seqContext
    ):
        targets, searches, search_map = self.visitChildren(ctx)
        if not isinstance(targets, list):
            targets = [targets]
        return ast.Tuple(
            elts=targets,
        )

    def visitStar_target(self, ctx: FandangoParser.Star_targetContext):
        if ctx.STAR():
            target, searches, search_map = self.visitStar_target(ctx.star_target())
            return ast.Starred(value=target), searches, search_map
        return self.visitTarget_with_star_atom(ctx.target_with_star_atom())

    def visitTarget_with_star_atom(
        self, ctx: FandangoParser.Target_with_star_atomContext
    ):
        if ctx.DOT():
            target, searches, search_map = self.visitT_primary(ctx.t_primary())
            return (
                ast.Attribute(value=target, attr=ctx.identifier().getText()),
                searches,
                search_map,
            )
        elif ctx.slices():
            tree, searches, search_map = self.visitT_primary(ctx.t_primary())
            return self._process_slices(ctx.slices(), tree, searches, search_map)
        return self.visitStar_atom(ctx.star_atom())

    def visitStar_atom(self, ctx: FandangoParser.Star_atomContext):
        if ctx.identifier():
            return ast.Name(id=ctx.identifier().getText()), [], {}
        elif ctx.target_with_star_atom():
            return self.visitTarget_with_star_atom(ctx.target_with_star_atom())
        elif ctx.OPEN_PAREN():
            if ctx.star_targets_tuple_seq():
                return self.visitStar_targets_tuple_seq(ctx.star_targets_tuple_seq())
            return ast.Tuple(elts=[]), [], {}
        elif ctx.OPEN_BRACK():
            if ctx.star_targets_list_seq():
                return self.visitStar_targets_list_seq(ctx.star_targets_list_seq())
            return ast.List(elts=[]), [], {}
        else:
            raise FandangoValueError(f"Unknown symbol: {ctx.getText()}")

    def visitT_primary(self, ctx: FandangoParser.T_primaryContext):
        if ctx.DOT():
            target, searches, search_map = self.visitT_primary(ctx.t_primary())
            return (
                ast.Attribute(value=target, attr=ctx.identifier().getText()),
                searches,
                search_map,
            )
        elif ctx.slices():
            tree, searches, search_map = self.visitT_primary(ctx.t_primary())
            return self._process_slices(ctx.slices(), tree, searches, search_map)
        elif ctx.genexp():
            tree, searches, search_map = self.visitT_primary(ctx.t_primary())
            gen_tree, gen_searches, gen_search_map = self.visitGenexp(ctx.genexp())
            return (
                ast.Call(func=tree, args=[gen_tree], keywords=[]),
                searches + gen_searches,
                {**search_map, **gen_search_map},
            )
        elif ctx.OPEN_PAREN():
            tree, searches, search_map = self.visitT_primary(ctx.t_primary())
            args, keywords = list(), list()
            if ctx.arguments():
                args_trees, args_searches, args_search_map = self.visitArguments(
                    ctx.arguments()
                )
                searches.extend(args_searches)
                search_map.update(args_search_map)
                for arg in args_trees:
                    if isinstance(arg, ast.keyword):
                        keywords.append(arg)
                    else:
                        args.append(arg)
            return (
                ast.Call(func=tree, args=args, keywords=keywords),
                searches,
                search_map,
            )
        return self.visitAtom(ctx.atom())

    def visitParameters(self, ctx: FandangoParser.ParametersContext):
        return self._arguments(
            ctx.slash_no_default() or ctx.slash_with_default(),
            ctx.param_no_default(),
            ctx.param_with_default(),
            ctx.star_etc(),
        )

    def visitLambda_parameters(self, ctx: FandangoParser.Lambda_parametersContext):
        return self._arguments(
            ctx.lambda_slash_no_default() or ctx.lambda_slash_with_default(),
            ctx.lambda_param_no_default(),
            ctx.lambda_param_with_default(),
            ctx.lambda_star_etc(),
        )

    def _arguments(self, slash, params_no_default, params_with_default, star_etc):
        posonlyargs, posonly_defaults, searches, search_map = (
            self.visit(slash) if slash else ([], [], [], {})
        )
        args, args_searches, args_search_map = self._visit_params(params_no_default)
        (
            args_with_default,
            defaults,
            defaults_searches,
            defaults_search_map,
        ) = self._visit_params_with_default(params_with_default)
        vararg, kwonlyargs, kw_defaults, kwarg, star_searches, star_search_map = (
            self.visit(star_etc) if star_etc else (None, [], [], None, [], {})
        )
        return (
            ast.arguments(
                posonlyargs=posonlyargs,
                args=args + args_with_default,
                vararg=vararg,
                kwonlyargs=kwonlyargs,
                kw_defaults=kw_defaults,
                kwarg=kwarg,
                defaults=posonly_defaults + defaults,
            ),
            searches + args_searches + defaults_searches + star_searches,
            {
                **search_map,
                **args_search_map,
                **defaults_search_map,
                **star_search_map,
            },
        )

    def _visit_params(self, params):
        args, searches, search_map = [], [], {}
        for param in params:
            arg, s, m = self.visit(param)
            args.append(arg)
            searches.extend(s)
            search_map.update(m)
        return args, searches, search_map

    def _visit_params_with_default(self, params):
        args, defaults, searches, search_map = [], [], [], {}
        for param in params:
            arg, default, s, m = self.visit(param)
            args.append(arg)
            defaults.append(default)
            searches.extend(s)
            search_map.update(m)
        return args, defaults, searches, search_map

    def _star_arguments(self, star_param, params_maybe_default, kwds_param):
        vararg, searches, search_map = (
            self.visit(star_param) if star_param else (None, [], {})
        )
        kwonlyargs, kw_defaults, kwonly_searches, kwonly_search_map = (
            self._visit_params_with_default(params_maybe_default)
        )
        kwarg, kwarg_searches, kwarg_search_map = (
            self.visit(kwds_param) if kwds_param else (None, [], {})
        )
        return (
            vararg,
            kwonlyargs,
            kw_defaults,
            kwarg,
            searches + kwonly_searches + kwarg_searches,
            {**search_map, **kwonly_search_map, **kwarg_search_map},
        )

    def _with_default(self, param, default):
        arg, searches, search_map = param
        if default is None:
            return arg, None, searches, search_map
        default_tree, default_searches, default_search_map = self.visitExpression(
            default.expression()
        )
        return (
            arg,
            default_tree,
            searches + default_searches,
            {**search_map, **default_search_map},
        )

    def visitSlash_no_default(self, ctx: FandangoParser.Slash_no_defaultContext):
        posonlyargs, searches, search_map = self._visit_params(ctx.param_no_default())
        return posonlyargs, [], searches, search_map

    def visitSlash_with_default(self, ctx: FandangoParser.Slash_with_defaultContext):
        posonlyargs, searches, search_map = self._visit_params(ctx.param_no_default())
        args_with_default, defaults, default_searches, default_search_map = (
            self._visit_params_with_default(ctx.param_with_default())
        )
        return (
            posonlyargs + args_with_default,
            defaults,
            searches + default_searches,
            {**search_map, **default_search_map},
        )

    def visitLambda_slash_no_default(
        self, ctx: FandangoParser.Lambda_slash_no_defaultContext
    ):
        posonlyargs, searches, search_map = self._visit_params(
            ctx.lambda_param_no_default()
        )
        return posonlyargs, [], searches, search_map

    def visitLambda_slash_with_default(
        self, ctx: FandangoParser.Lambda_slash_with_defaultContext
    ):
        posonlyargs, searches, search_map = self._visit_params(
            ctx.lambda_param_no_default()
        )
        args_with_default, defaults, default_searches, default_search_map = (
            self._visit_params_with_default(ctx.lambda_param_with_default())
        )
        return (
            posonlyargs + args_with_default,
            defaults,
            searches + default_searches,
            {**search_map, **default_search_map},
        )

    def visitStar_etc(self, ctx: FandangoParser.Star_etcContext):
        return self._star_arguments(
            ctx.param_no_default() or ctx.param_no_default_star_annotation(),
            ctx.param_maybe_default(),
            ctx.kwds().param_no_default() if ctx.kwds() else None,
        )

    def visitLambda_star_etc(self, ctx: FandangoParser.Lambda_star_etcContext):
        return self._star_arguments(
            ctx.lambda_param_no_default(),
            ctx.lambda_param_maybe_default(),
            ctx.lambda_kwds().lambda_param_no_default() if ctx.lambda_kwds() else None,
        )

    def visitParam_no_default(self, ctx: FandangoParser.Param_no_defaultContext):
        return self.visitParam(ctx.param())

    def visitParam_no_default_star_annotation(
        self, ctx: FandangoParser.Param_no_default_star_annotationContext
    ):
        return self.visitParam_star_annotation(ctx.param_star_annotation())

    def visitParam_with_default(self, ctx: FandangoParser.Param_with_defaultContext):
        return self._with_default(self.visitParam(ctx.param()), ctx.default())

    def visitParam_maybe_default(self, ctx: FandangoParser.Param_maybe_defaultContext):
        return self._with_default(self.visitParam(ctx.param()), ctx.default())

    def visitLambda_param_no_default(
        self, ctx: FandangoParser.Lambda_param_no_defaultContext
    ):
        return self.visitLambda_param(ctx.lambda_param())

    def visitLambda_param_with_default(
        self, ctx: FandangoParser.Lambda_param_with_defaultContext
    ):
        return self._with_default(
            self.visitLambda_param(ctx.lambda_param()), ctx.default()
        )

    def visitLambda_param_maybe_default(
        self, ctx: FandangoParser.Lambda_param_maybe_defaultContext
    ):
        return self._with_default(
            self.visitLambda_param(ctx.lambda_param()), ctx.default()
        )

    def visitLambda_param(self, ctx: FandangoParser.Lambda_paramContext):
        return ast.arg(arg=ctx.identifier().getText()), [], {}

    def visitLambdef(self, ctx: FandangoParser.LambdefContext):
        if ctx.lambda_params():
            args, searches, search_map = self.visitLambda_parameters(
                ctx.lambda_params().lambda_parameters()
            )
        else:
            args, searches, search_map = (
                ast.arguments(
                    posonlyargs=[], args=[], kwonlyargs=[], kw_defaults=[], defaults=[]
                ),
                [],
                {},
            )
        body, body_searches, body_search_map = self.visitExpression(ctx.expression())
        return (
            ast.Lambda(args=args, body=body),
            searches + body_searches,
            {**search_map, **body_search_map},
        )

    def visitParam(self, ctx: FandangoParser.ParamContext):
        if ctx.annotation():
            annotation, searches, search_map = self.visitExpression(
                ctx.annotation().expression()
            )
        else:
            annotation, searches, search_map = None, [], {}
        return (
            ast.arg(
                arg=ctx.identifier().getText(),
                annotation=annotation,
            ),
            searches,
            search_map,
        )

    def visitParam_star_annotation(
        self, ctx: FandangoParser.Param_star_annotationContext
    ):
        if ctx.star_annotation():
            annotation, searches, search_map = self.visitStar_expression(
                ctx.star_annotation().expression()
            )
        else:
            annotation, searches, search_map = None, [], {}
        return (
            ast.arg(
                arg=ctx.identifier().getText(),
                annotation=annotation,
            ),
            searches,
            search_map,
        )

    def visitSingle_target(self, ctx: FandangoParser.Single_targetContext):
        if ctx.identifier():
            return ast.Name(id=ctx.identifier().getText()), [], {}
        elif ctx.single_subscript_attribute_target():
            return self.visitSingle_subscript_attribute_target(
                ctx.single_subscript_attribute_target()
            )
        else:
            return self.visitSingle_target(ctx.single_target())

    def visitSingle_subscript_attribute_target(
        self, ctx: FandangoParser.Single_subscript_attribute_targetContext
    ):
        tree, searches, search_map = self.visitT_primary(ctx.t_primary())
        if ctx.DOT():
            return (
                ast.Attribute(value=tree, attr=ctx.identifier().getText()),
                searches,
                search_map,
            )
        else:
            return self._process_slices(ctx.slices(), tree, searches, search_map)

    def visitDel_target(self, ctx: FandangoParser.Del_targetContext):
        if ctx.DOT():
            tree, searches, search_map = self.visitT_primary(ctx.t_primary())
            return (
                ast.Attribute(value=tree, attr=ctx.identifier().getText()),
                searches,
                search_map,
            )
        elif ctx.slices():
            tree, searches, search_map = self.visitT_primary(ctx.t_primary())
            return self._process_slices(ctx.slices(), tree, searches, search_map)
        else:
            return self.visitDel_t_atom(ctx.del_t_atom())

    def visitDel_t_atom(self, ctx: FandangoParser.Del_t_atomContext):
        if ctx.identifier():
            return ast.Name(id=ctx.identifier().getText()), [], {}
        else:
            if ctx.del_targets():
                trees, searches, search_map = self.visitDel_targets(ctx.del_targets())
            else:
                trees, searches, search_map = self.defaultResult()
            if ctx.OPEN_PAREN():
                return ast.Tuple(elts=trees), searches, search_map
            else:
                return ast.List(elts=trees), searches, search_map

    def visitStar_expressions(self, ctx: FandangoParser.Star_expressionsContext):
        expressions, searches, search_map = self.visitChildren(ctx)
        if isinstance(expressions, list):
            if len(expressions) == 1:
                expression = expressions[0]
            else:
                expression = ast.Tuple(elts=expressions)
        else:
            expression = expressions
        return expression, searches, search_map

    def visitStar_expression(self, ctx: FandangoParser.Star_expressionContext):
        if ctx.STAR():
            tree, searches, search_map = self.visitBitwise_or(ctx.bitwise_or())
            return ast.Starred(value=tree), searches, search_map
        else:
            return self.visitExpression(ctx.expression())


class PythonProcessor(FandangoParserVisitor):
    def __init__(self) -> None:
        self.search_processor = SearchProcessor(Grammar.dummy())

    def get_code(self, stmts: list[FandangoParser.PythonContext]) -> ast.Module:
        return ast.Module(
            body=[tree for stmt in stmts for tree in self.visitPython(stmt)],
            type_ignores=[],
        )

    def visitPython(self, ctx: FandangoParser.PythonContext):
        if ctx.compound_stmt():
            return [self.visitCompound_stmt(ctx.compound_stmt())]
        return [self.visitSimple_stmt(stmt) for stmt in ctx.simple_stmt()]

    def get_expression(self, expression):
        if expression:
            tree, searches, _ = self.search_processor.visit(expression)
            if searches:
                raise FandangoValueError(
                    "Nonterminals can only be used in grammars and constraints, "
                    f"not in regular Python code: {expression.getText()}"
                )
            return tree
        return None

    def visitStatements(self, ctx: FandangoParser.StatementsContext):
        return [tree for stmt in ctx.stmt() for tree in self.visitStmt(stmt)]

    def visitSimple_stmts(self, ctx: FandangoParser.Simple_stmtsContext):
        return [self.visitSimple_stmt(stmt) for stmt in ctx.simple_stmt()]

    def visitStmt(self, ctx: FandangoParser.StmtContext):
        if ctx.compound_stmt():
            return [self.visitCompound_stmt(ctx.compound_stmt())]
        elif ctx.simple_stmts():
            return self.visitSimple_stmts(ctx.simple_stmts())
        else:
            raise FandangoValueError(f"Unknown symbol: {ctx.getText()}")

    def visitSimple_stmt(self, ctx: FandangoParser.Simple_stmtContext):
        if ctx.assignment():
            return self.visitAssignment(ctx.assignment())
        elif ctx.type_alias():
            return self.visitType_alias(ctx.type_alias())
        elif ctx.star_expressions():
            return ast.Expr(value=self.get_expression(ctx.star_expressions()))
        elif ctx.return_stmt():
            return self.visitReturn_stmt(ctx.return_stmt())
        elif ctx.import_stmt():
            return self.visitImport_stmt(ctx.import_stmt())
        elif ctx.raise_stmt():
            return self.visitRaise_stmt(ctx.raise_stmt())
        elif ctx.PASS():
            return ast.Pass()
        elif ctx.del_stmt():
            return self.visitDel_stmt(ctx.del_stmt())
        elif ctx.yield_stmt():
            return self.visitYield_stmt(ctx.yield_stmt())
        elif ctx.assert_stmt():
            return self.visitAssert_stmt(ctx.assert_stmt())
        elif ctx.BREAK():
            return ast.Break()
        elif ctx.CONTINUE():
            return ast.Continue()
        elif ctx.global_stmt():
            return self.visitGlobal_stmt(ctx.global_stmt())
        elif ctx.nonlocal_stmt():
            return self.visitNonlocal_stmt(ctx.nonlocal_stmt())
        else:
            raise FandangoValueError(f"Unknown symbol: {ctx.getText()}")

    def visitAssignment(self, ctx: FandangoParser.AssignmentContext):
        if ctx.COLON():
            right = self.get_expression(ctx.annotated_rhs())
            if ctx.identifier():
                return ast.AnnAssign(
                    target=ast.Name(id=ctx.identifier().getText()),
                    annotation=self.get_expression(ctx.expression()),
                    value=right,
                    simple=1,
                )
            if ctx.single_target():
                left = self.get_expression(ctx.single_target())
            elif ctx.single_subscript_attribute_target():
                left = self.get_expression(ctx.single_subscript_attribute_target())
            else:
                raise FandangoValueError(
                    f"Unsupported left hand side for assignment {ctx.getText()}"
                )
            return ast.AnnAssign(
                target=left,
                annotation=self.get_expression(ctx.expression()),
                value=right,
                simple=0,
                lineno=0,
            )
        else:
            if ctx.yield_expr():
                value = self.get_expression(ctx.yield_expr())
            elif ctx.star_expressions():
                value = self.get_expression(ctx.star_expressions())
            else:
                raise FandangoValueError(
                    f"Unsupported right hand side for assignment {ctx.getText()}"
                )
            if ctx.ASSIGN():
                return ast.Assign(
                    targets=[
                        self.get_expression(target) for target in ctx.star_targets()
                    ],
                    value=value,
                    lineno=0,
                )
            aug: FandangoParser.AugassignContext = ctx.augassign()
            op: ast.operator
            if aug.ADD_ASSIGN():
                op = ast.Add()
            elif aug.SUB_ASSIGN():
                op = ast.Sub()
            elif aug.MULT_ASSIGN():
                op = ast.Mult()
            elif aug.AT_ASSIGN():
                op = ast.MatMult()
            elif aug.DIV_ASSIGN():
                op = ast.Div()
            elif aug.MOD_ASSIGN():
                op = ast.Mod()
            elif aug.AND_ASSIGN():
                op = ast.BitAnd()
            elif aug.OR_ASSIGN():
                op = ast.BitOr()
            elif aug.XOR_ASSIGN():
                op = ast.BitXor()
            elif aug.LEFT_SHIFT_ASSIGN():
                op = ast.LShift()
            elif aug.RIGHT_SHIFT_ASSIGN():
                op = ast.RShift()
            elif aug.POWER_ASSIGN():
                op = ast.Pow()
            elif aug.IDIV_ASSIGN():
                op = ast.FloorDiv()
            else:
                raise FandangoValueError(
                    f"Unsupported operator for augmented assignment: {aug.getText()}"
                )
            return ast.AugAssign(
                target=self.get_expression(ctx.single_target()),
                op=op,
                value=value,
                lineno=0,
            )

    def visitType_alias(self, ctx: FandangoParser.Type_aliasContext):
        raise UnsupportedOperation(
            "Type alias currently not supported: {ctx.getText()}"
        )

    def visitReturn_stmt(self, ctx: FandangoParser.Return_stmtContext):
        return ast.Return(value=self.get_expression(ctx.star_expressions()))

    def visitRaise_stmt(self, ctx: FandangoParser.Raise_stmtContext):
        return ast.Raise(
            exc=self.get_expression(ctx.expression(0)),
            cause=self.get_expression(ctx.expression(1)),
        )

    def visitGlobal_stmt(self, ctx: FandangoParser.Global_stmtContext):
        return ast.Global(names=[name.getText() for name in ctx.identifier()])

    def visitNonlocal_stmt(self, ctx: FandangoParser.Nonlocal_stmtContext):
        return ast.Nonlocal(names=[name.getText() for name in ctx.identifier()])

    def visitDel_stmt(self, ctx: FandangoParser.Del_stmtContext):
        return ast.Delete(targets=self.get_expression(ctx.del_targets()))

    def visitYield_stmt(self, ctx: FandangoParser.Yield_stmtContext):
        return ast.Expr(value=self.get_expression(ctx.yield_expr()))

    def visitAssert_stmt(self, ctx: FandangoParser.Assert_stmtContext):
        return ast.Assert(
            test=self.get_expression(ctx.expression(0)),
            msg=self.get_expression(ctx.expression(1)),
        )

    def visitImport_stmt(self, ctx: FandangoParser.Import_stmtContext):
        if ctx.import_name():
            return self.visitImport_name(ctx.import_name())
        elif ctx.import_from():
            return self.visitImport_from(ctx.import_from())
        else:
            raise FandangoValueError(f"Unknown symbol: {ctx.getText()}")

    def visitImport_name(self, ctx: FandangoParser.Import_nameContext):
        return ast.Import(names=self.visitDotted_as_names(ctx.dotted_as_names()))

    def visitImport_from(self, ctx: FandangoParser.Import_fromContext):
        level = len(ctx.DOT()) + 3 * len(ctx.ELLIPSIS())
        return ast.ImportFrom(
            module=ctx.dotted_name().getText() if ctx.dotted_name() else None,
            names=self.visitImport_from_targets(ctx.import_from_targets()),
            level=level,
        )

    def visitDotted_as_names(self, ctx: FandangoParser.Dotted_as_namesContext):
        return [self.visitDotted_as_name(name) for name in ctx.dotted_as_name()]

    def visitDotted_as_name(self, ctx: FandangoParser.Dotted_as_nameContext):
        return ast.alias(
            name=ctx.dotted_name().getText(),
            asname=ctx.identifier().getText() if ctx.identifier() else None,
        )

    def visitImport_from_targets(self, ctx: FandangoParser.Import_from_targetsContext):
        if ctx.STAR():
            return [ast.alias(name="*", asname=None)]
        else:
            return self.visitImport_from_as_names(ctx.import_from_as_names())

    def visitImport_from_as_names(
        self, ctx: FandangoParser.Import_from_as_namesContext
    ):
        return [
            self.visitImport_from_as_name(name) for name in ctx.import_from_as_name()
        ]

    def visitImport_from_as_name(self, ctx: FandangoParser.Import_from_as_nameContext):
        return ast.alias(
            name=ctx.identifier(0).getText(),
            asname=ctx.identifier(1).getText() if ctx.identifier(1) else None,
        )

    def visitCompound_stmt(self, ctx: FandangoParser.Compound_stmtContext):
        if ctx.function_def():
            return self.visitFunction_def(ctx.function_def())
        elif ctx.if_stmt():
            return self.visitIf_stmt(ctx.if_stmt())
        elif ctx.class_def():
            return self.visitClass_def(ctx.class_def())
        elif ctx.with_stmt():
            return self.visitWith_stmt(ctx.with_stmt())
        elif ctx.for_stmt():
            return self.visitFor_stmt(ctx.for_stmt())
        elif ctx.try_stmt():
            return self.visitTry_stmt(ctx.try_stmt())
        elif ctx.while_stmt():
            return self.visitWhile_stmt(ctx.while_stmt())
        elif ctx.match_stmt():
            return self.visitMatch_stmt(ctx.match_stmt())
        else:
            raise FandangoValueError(f"Unknown symbol: {ctx.getText()}")

    def visitClass_def(self, ctx: FandangoParser.Class_defContext):
        class_def = self.visitClass_def_raw(ctx.class_def_raw())
        if ctx.decorators():
            class_def.decorator_list = self.visitDecorators(ctx.decorators())
        return class_def

    def visitClass_def_raw(self, ctx: FandangoParser.Class_def_rawContext):
        bases = list()
        keywords = list()
        if ctx.type_params():
            raise UnsupportedOperation(
                f"Type params unsupported for class definitions {ctx.getText()}"
            )
        if ctx.arguments():
            base_trees, base_searches, _ = self.search_processor.visitArguments(
                ctx.arguments()
            )
            if base_searches:
                raise FandangoValueError(
                    "Nonterminals can only be used in grammars and constraints, "
                    f"not in regular Python code: {ctx.getText()}"
                )
            for base in base_trees:
                if isinstance(base, ast.keyword):
                    keywords.append(base)
                else:
                    bases.append(base)
        body = self.visitBlock(ctx.block())
        return ast.ClassDef(  # type: ignore [call-arg, unused-ignore] # depends on python version
            name=ctx.identifier().getText(),
            bases=bases,
            keywords=keywords,
            body=body,
            decorator_list=[],
        )

    def visitFunction_def(self, ctx: FandangoParser.Function_defContext):
        function_def = self.visitFunction_def_raw(ctx.function_def_raw())
        if ctx.decorators():
            function_def.decorator_list = self.visitDecorators(ctx.decorators())
        return function_def

    def visitFunction_def_raw(self, ctx: FandangoParser.Function_def_rawContext):
        if ctx.type_params():
            raise UnsupportedOperation(
                f"Type params unsupported for class definitions: {ctx.getText()}"
            )
        if ctx.params():
            params = self.visitParams(ctx.params())
        else:
            params = list()
        body = self.visitBlock(ctx.block())
        class_: type[ast.FunctionDef | ast.AsyncFunctionDef]
        if ctx.ASYNC():
            class_ = ast.AsyncFunctionDef
        else:
            class_ = ast.FunctionDef
        return class_(  # type: ignore [call-overload, unused-ignore] # depends on python version
            name=ctx.identifier().getText(),
            args=params,
            body=body,
            decorator_list=[],
            returns=self.get_expression(ctx.expression()),
            type_comment=None,
            lineno=0,
            end_lineno=0,
            col_offset=0,
            end_col_offset=0,
        )

    def visitDecorators(self, ctx: FandangoParser.DecoratorsContext):
        decorators = list()
        for expression in ctx.named_expression():
            tree, searches, _ = self.search_processor.visitNamed_expression(expression)
            if searches:
                raise FandangoValueError(
                    "Nonterminals can only be used in grammars and constraints, "
                    f"not in regular Python code: {ctx.getText()}"
                )
            decorators.append(tree)
        return decorators

    def visitBlock(self, ctx: FandangoParser.BlockContext):
        if ctx.statements():
            return self.visitStatements(ctx.statements())
        elif ctx.simple_stmts():
            return self.visitSimple_stmts(ctx.simple_stmts())
        else:
            raise FandangoValueError(f"Unknown symbol: {ctx.getText()}")

    def visitParams(self, ctx: FandangoParser.ParamsContext):
        return self.get_expression(ctx.parameters())

    def _process_if(
        self, ctx: FandangoParser.If_stmtContext | FandangoParser.Elif_stmtContext
    ):
        test = self.get_expression(ctx.named_expression())
        body = self.visitBlock(ctx.block())
        if ctx.elif_stmt():
            orelse = [self._process_if(ctx.elif_stmt())]
        elif ctx.else_block():
            orelse = self.visitBlock(ctx.else_block().block())
        else:
            orelse = []
        return ast.If(
            test=test,
            body=body,
            orelse=orelse,
        )

    def visitIf_stmt(self, ctx: FandangoParser.If_stmtContext):
        return self._process_if(ctx)

    def visitElif_stmt(self, ctx: FandangoParser.Elif_stmtContext):
        return self._process_if(ctx)

    def visitWith_stmt(self, ctx: FandangoParser.With_stmtContext):
        items = [self.visitWith_item(item) for item in ctx.with_item()]
        body = self.visitBlock(ctx.block())
        if ctx.ASYNC():
            return ast.AsyncWith(
                items=items,
                body=body,
                lineno=0,
            )
        return ast.With(
            items=items,
            body=body,
            lineno=0,
        )

    def visitWith_item(self, ctx: FandangoParser.With_itemContext):
        return ast.withitem(
            context_expr=self.get_expression(ctx.expression()),
            optional_vars=self.get_expression(ctx.star_target()),
        )

    def visitFor_stmt(self, ctx: FandangoParser.For_stmtContext):
        target = self.get_expression(ctx.star_targets())
        iter_ = self.get_expression(ctx.star_expressions())
        body = self.visitBlock(ctx.block())
        if ctx.else_block():
            orelse = self.visitBlock(ctx.else_block().block())
        else:
            orelse = None
        if ctx.ASYNC():
            return ast.AsyncFor(
                target=target,
                iter=iter_,
                body=body,
                orelse=orelse,
                lineno=0,
            )
        return ast.For(
            target=target,
            iter=iter_,
            body=body,
            orelse=orelse,
            lineno=0,
        )

    def visitWhile_stmt(self, ctx: FandangoParser.While_stmtContext):
        if ctx.else_block():
            orelse = self.visitBlock(ctx.else_block().block())
        else:
            orelse = None
        return ast.While(
            test=self.get_expression(ctx.named_expression()),
            body=self.visitBlock(ctx.block()),
            orelse=orelse,
        )

    def visitTry_stmt(self, ctx: FandangoParser.Try_stmtContext):
        body = self.visitBlock(ctx.block())
        if ctx.else_block():
            orelse = self.visitBlock(ctx.else_block().block())
        else:
            orelse = None
        if ctx.finally_block():
            finalbody = self.visitBlock(ctx.finally_block().block())
        else:
            finalbody = None
        if ctx.except_star_block():
            return ast.TryStar(
                body=body,
                handlers=[
                    self.visitExcept_star_block(handler)
                    for handler in ctx.except_star_block()
                ],
                orelse=orelse,
                finalbody=finalbody,
            )
        return ast.Try(
            body=body,
            handlers=[
                self.visitExcept_block(handler) for handler in ctx.except_block()
            ],
            orelse=orelse,
            finalbody=finalbody,
        )

    def visitExcept_block(self, ctx: FandangoParser.Except_blockContext):
        if ctx.identifier():
            name = ctx.identifier().getText()
        else:
            name = None
        return ast.ExceptHandler(
            type=self.get_expression(ctx.expression()),
            name=name,
            body=self.visitBlock(ctx.block()),
        )

    def visitExcept_star_block(self, ctx: FandangoParser.Except_star_blockContext):
        if ctx.identifier():
            name = ctx.identifier().getText()
        else:
            name = None
        return ast.ExceptHandler(
            type=self.get_expression(ctx.expression()),
            name=name,
            body=self.visitBlock(ctx.block()),
        )

    def visitMatch_stmt(self, ctx: FandangoParser.Match_stmtContext):
        raise UnsupportedOperation(
            f"Match statement currently not supported: {ctx.getText()}"
        )
