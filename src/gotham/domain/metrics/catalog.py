"""The metrics every company can be compared by: the one place that defines them (D-244).

A metric is a meaning, not a tag. ``tags`` are the official names it is usually filed
under, best first; they only propose a line. ``choice`` says what to do when a company
files two of them with different figures in one period:

- ``RANKED``: they are different facts, and the first is the one meant here;
- ``TOTAL``: one is a part of the other, so the total has to be shown by the filing's own
  arithmetic or by its outline (``checks.py``). When neither shows it, a person decides;
- ``SUM``: companies file it in parts that stand side by side (``parts``), and the metric
  is all of them together.

A tag of one company does not belong here: its line gets the key by its name and the
arithmetic, or from an admin. Where a name alone was right in practice, ``said`` lists it.

Pure data: no I/O.
"""

from __future__ import annotations

from typing import NamedTuple

__all__ = ["METRICS", "RANKED", "SUM", "TOTAL", "Metric", "Part", "metric"]

RANKED = "ranked"
TOTAL = "total"
SUM = "sum"


class Part(NamedTuple):
    """One part of a ``SUM`` metric. Of its ``tags`` only the first one filed counts."""

    tags: tuple[str, ...]
    #: the tags this part already includes, when a company files both
    covers: tuple[str, ...] = ()


class Metric(NamedTuple):
    key: str
    label: str
    #: where the line stands; a later statement is read only when the first has none
    statements: tuple[str, ...]
    meaning: str
    tags: tuple[str, ...]
    choice: str = RANKED
    #: how a line without a known tag may be called (it still needs the arithmetic)
    name: str | None = None
    #: names so clear that a line without a known tag is the metric by its name alone
    said: str | None = None
    #: the metric may be filed as one line for products and one for services
    by_kind: bool = False
    #: tags that count only while the company reports no line for this other metric
    only_without: tuple[str, tuple[str, ...]] | None = None
    parts: tuple[Part, ...] = ()
    #: tags of nearly the same scope: one may stand in for another in other periods
    alike: tuple[str, ...] = ()
    #: the total TrueGrids puts on the statement when the company files only parts of it
    ours: str = ""
    #: nearly every company reports it, so a company without a line is worth a question
    expected: bool = False
    #: the ratio engine works it out when all of these have a line
    worked_out_from: tuple[str, ...] = ()


METRICS: tuple[Metric, ...] = (
    Metric(
        key="cost_of_revenue",
        label="Cost of Revenues",
        statements=("income",),
        meaning="All cost of the goods and services sold.",
        tags=(
            "us-gaap:CostOfGoodsAndServicesSold",
            "us-gaap:CostOfRevenue",
            "us-gaap:CostOfGoodsSold",
            "us-gaap:CostOfGoodsAndServiceExcludingDepreciationDepletionAndAmortization",
            "us-gaap:CostOfServices",
            "custom:CostOfRevenue",
            "custom:CostOfGoodsAndServicesSold",
            "ifrs-full:CostOfSales",
        ),
        choice=TOTAL,
        name=r"^(total )?costs? of (goods|net sales|revenues?|sales|products|services)\b",
        by_kind=True,
        ours="system:CostOfRevenue",
    ),
    Metric(
        key="dps_declared",
        label="Common Stock, Dividends, Per Share, Declared",
        statements=("income",),
        meaning="Dividends per share declared",
        tags=(
            "us-gaap:CommonStockDividendsPerShareDeclared",
            "us-gaap:CommonStockDividendsPerShareCashPaid",
        ),
    ),
    Metric(
        key="eps_basic",
        label="Earnings Per Share, Basic",
        statements=("income",),
        meaning="Basic earnings per share",
        tags=(
            "us-gaap:EarningsPerShareBasic",
            "us-gaap:EarningsPerShareBasicAndDiluted",
            "custom:Basic",
            "ifrs-full:BasicEarningsLossPerShare",
        ),
    ),
    Metric(
        key="eps_diluted",
        label="Earnings Per Share, Diluted",
        statements=("income",),
        meaning="Diluted only: a basic figure never stands in for it.",
        tags=(
            "us-gaap:EarningsPerShareDiluted",
            "us-gaap:EarningsPerShareBasicAndDiluted",
            "custom:EarningsPerAdsAttributableToOrdinaryShareholders",
            "custom:Diluted",
            "ifrs-full:DilutedEarningsLossPerShare",
        ),
    ),
    Metric(
        key="gain_loss_on_sale_of_properties",
        label="Gain (Loss) on Sale of Properties",
        statements=(
            "income",
            "cashflow",
        ),
        meaning="Gain or loss on disposition of real estate properties (excluded from REIT FFO)",
        tags=(
            "us-gaap:GainLossOnSaleOfProperties",
            "us-gaap:GainsLossesOnSalesOfInvestmentRealEstate",
            "us-gaap:RealEstateHeldforsaleGainLossOnSale",
        ),
    ),
    Metric(
        key="gross_profit",
        label="Gross Profit",
        statements=("income",),
        meaning="Gross profit (Revenues minus Cost of Revenues)",
        tags=(
            "us-gaap:GrossProfit",
            "ifrs-full:GrossProfit",
        ),
        ours="system:GrossProfit",
    ),
    Metric(
        key="income_tax",
        label="Income Tax Expense (Benefit)",
        statements=("income",),
        meaning="Income tax provision / benefit",
        tags=(
            "us-gaap:IncomeTaxExpenseBenefit",
            "custom:IncomeTaxExpenses",
            "ifrs-full:IncomeTaxExpenseContinuingOperations",
        ),
    ),
    Metric(
        key="interest_expense",
        label="Interest Expense",
        statements=("income",),
        meaning="Interest and debt expense",
        tags=(
            "us-gaap:InterestExpense",
            "us-gaap:InterestExpenseNonoperating",
            "us-gaap:InterestAndDebtExpense",
            "custom:InterestExpense",
            "us-gaap:InterestIncomeExpenseNonoperatingNet",
            "ifrs-full:FinanceCosts",
            "us-gaap:InterestExpenseOperating",
        ),
        choice=TOTAL,
    ),
    Metric(
        key="interest_income",
        label="Total Interest Income",
        statements=("income",),
        meaning="Total interest and dividend income",
        tags=(
            "us-gaap:InterestIncome",
            "us-gaap:InterestAndDividendIncomeOperating",
            "us-gaap:InterestIncomeOperating",
            "us-gaap:InterestAndFeeIncomeLoansAndLeases",
            "us-gaap:InterestIncomeDebtSecuritiesAvailableForSale",
            "us-gaap:InterestIncomeDebtSecuritiesHeldToMaturity",
            "us-gaap:InterestIncomeFederalFundsSoldAndSecuritiesPurchasedUnderAgreementsToResell",
            "us-gaap:InvestmentIncomeInterest",
            "us-gaap:InvestmentIncomeInterestAndDividend",
            "us-gaap:InterestAndDividendIncomeSecurities",
            "us-gaap:InterestAndFeeIncomeLoansConsumer",
            "us-gaap:InterestAndFeeIncomeLoansCommercial",
            "us-gaap:InterestIncomeOther",
            "ifrs-full:InterestIncome",
            "custom:InterestIncome",
        ),
        choice=TOTAL,
    ),
    Metric(
        key="net_income",
        label="Net Income (Loss)",
        statements=(
            "income",
            "cashflow",
        ),
        meaning="Profit that belongs to the shareholders of the parent company, before preferred dividends.",
        tags=(
            "us-gaap:NetIncomeLoss",
            "ifrs-full:ProfitLossAttributableToOwnersOfParent",
            "us-gaap:NetIncomeLossAvailableToCommonStockholdersBasic",
            "custom:NetIncomeAttributableToOrdinaryShareholders",
            "us-gaap:ProfitLoss",
            "custom:NetIncome",
            "ifrs-full:ProfitLoss",
        ),
        expected=True,
        ours="system:NetIncomeLoss",
    ),
    Metric(
        key="total_profit",
        label="Net Income (Loss), Including Noncontrolling Interests",
        statements=("income",),
        meaning="Profit of the parent's shareholders and of the noncontrolling interests together.",
        tags=(
            "us-gaap:ProfitLoss",
            "ifrs-full:ProfitLoss",
        ),
    ),
    Metric(
        key="minority_profit",
        label="Net Income (Loss) of Noncontrolling Interests",
        statements=("income",),
        meaning="The part of the total profit that belongs to noncontrolling interests.",
        tags=(
            "us-gaap:NetIncomeLossAttributableToNoncontrollingInterest",
            "ifrs-full:ProfitLossAttributableToNoncontrollingInterests",
        ),
    ),
    Metric(
        key="net_interest_income",
        label="Net Interest Income",
        statements=("income",),
        meaning="Net interest income (interest income minus interest expense)",
        tags=(
            "us-gaap:NetInterestIncome",
            "us-gaap:InterestIncomeNetOfInterestExpense",
            "us-gaap:InterestIncomeExpenseNet",
            "custom:NetInterestIncome",
            "ifrs-full:NetInterestIncome",
        ),
    ),
    Metric(
        key="non_interest_expense",
        label="Total Non-Interest Expense",
        statements=("income",),
        meaning="Total non-interest expense for banks and financial institutions",
        tags=(
            "us-gaap:NoninterestExpense",
            "custom:NoninterestExpense",
        ),
    ),
    Metric(
        key="non_interest_income",
        label="Total Non-Interest Income",
        statements=("income",),
        meaning="Total non-interest income for banks and financial institutions",
        tags=(
            "us-gaap:NoninterestIncome",
            "custom:NoninterestIncome",
        ),
    ),
    Metric(
        key="operating_expenses",
        label="Operating Expenses",
        statements=("income",),
        meaning="Operating costs after the cost of revenue. All costs, when the company reports no cost of revenue.",
        tags=(
            "us-gaap:OperatingExpenses",
            "us-gaap:NoninterestExpense",
            "custom:OperatingExpenses",
            "custom:TotalOperatingExpenses",
            "ifrs-full:OperatingExpense",
        ),
        choice=TOTAL,
        only_without=(
            "cost_of_revenue",
            (
                "us-gaap:CostsAndExpenses",
                "us-gaap:OperatingCostsAndExpenses",
                "custom:CostsAndExpenses",
            ),
        ),
    ),
    Metric(
        key="operating_income",
        label="Operating Income (Loss)",
        statements=("income",),
        meaning="Operating income / EBIT from operations",
        tags=(
            "us-gaap:OperatingIncomeLoss",
            "custom:OperatingProfit",
            "custom:IncomeLossFromOperations",
            "ifrs-full:ProfitLossFromOperatingActivities",
        ),
        ours="system:OperatingIncome",
    ),
    Metric(
        key="policyholder_benefits",
        label="Policyholder Benefits and Claims Incurred",
        statements=("income",),
        meaning="Net insurance claims, losses, and policyholder benefits incurred",
        tags=(
            "us-gaap:PolicyholderBenefitsAndClaimsIncurredNet",
            "us-gaap:LiabilityForUnpaidClaimsAndClaimsAdjustmentExpenseIncurredClaims1",
            "us-gaap:BenefitsLossesAndExpenses",
            "us-gaap:IncurredClaimsPropertyCasualtyAndLiability",
            "ifrs-full:InsuranceServiceExpenses",
        ),
        choice=TOTAL,
    ),
    Metric(
        key="premiums_earned",
        label="Net Premiums Earned",
        statements=("income",),
        meaning="Net insurance premiums earned",
        tags=(
            "us-gaap:PremiumsEarnedNet",
            "us-gaap:PremiumsEarnedNetPropertyAndCasualty",
            "us-gaap:PremiumsEarnedNetLife",
            "us-gaap:InsuranceServicesRevenue",
            "ifrs-full:InsuranceRevenue",
        ),
    ),
    Metric(
        key="pretax_income",
        label="Income (Loss) Before Income Taxes",
        statements=("income",),
        meaning="Earnings before taxes (EBT)",
        tags=(
            "us-gaap:IncomeLossFromContinuingOperationsBeforeIncomeTaxesMinorityInterestAndIncomeLossFromEquityMethodInvestments",
            "us-gaap:IncomeLossFromContinuingOperationsBeforeIncomeTaxesExtraordinaryItemsNoncontrollingInterest",
            "us-gaap:IncomeLossFromContinuingOperationsBeforeIncomeTaxesDomestic",
            "custom:IncomeBeforeIncomeTaxAndShareOfResultsOfEquityMethodInvestees",
            "custom:ProfitBeforeIncomeTaxAndShareOfResultsOfEquityInvestees",
            "ifrs-full:ProfitLossBeforeTax",
        ),
        said=r"^(net )?(income|earnings|profit|loss|\(loss\))( ?/? ?\(?(loss|income|earnings|profit)(es)?\)?)?( from (continuing )?operations)?,? before (the )?(provisions? for |benefit from )?(income )?tax(es)?$",
        expected=True,
    ),
    Metric(
        key="provision_for_credit_losses",
        label="Provision for Credit Losses",
        statements=(
            "income",
            "cashflow",
        ),
        meaning="Provision for loan, lease, and credit losses",
        tags=(
            "us-gaap:ProvisionForLoanLeaseAndOtherLosses",
            "us-gaap:ProvisionForLoanLossesExpensed",
            "us-gaap:ProvisionForCreditLosses",
            "ifrs-full:ImpairmentLossReversalOfImpairmentLossDeterminedInAccordanceWithIFRS9",
        ),
    ),
    Metric(
        key="rd_expense",
        label="Research and Development Expense",
        statements=("income",),
        meaning="Research and development expense",
        tags=(
            "us-gaap:ResearchAndDevelopmentExpense",
            "us-gaap:ResearchAndDevelopmentExpenseExcludingAcquiredInProcessCost",
            "ifrs-full:ResearchAndDevelopmentExpense",
        ),
    ),
    Metric(
        key="real_estate_depreciation",
        label="Real Estate Depreciation and Amortization",
        statements=(
            "income",
            "cashflow",
        ),
        meaning="Real estate property depreciation and amortization for REIT FFO",
        tags=(
            "us-gaap:DepreciationAndAmortization",
            "us-gaap:RealEstateInvestmentPropertyDepreciation",
            "us-gaap:Depreciation",
        ),
    ),
    Metric(
        key="revenue",
        label="Total Revenues",
        statements=("income",),
        meaning="All revenue of the company: the total, never one kind of it. For a bank, after interest expense.",
        tags=(
            "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax",
            "us-gaap:Revenues",
            "us-gaap:SalesRevenueNet",
            "us-gaap:RevenuesNetOfInterestExpense",
            "us-gaap:RevenueFromContractWithCustomerIncludingAssessedTax",
            "us-gaap:TotalRevenuesAndOtherIncome",
            "us-gaap:RegulatedAndUnregulatedOperatingRevenue",
            "us-gaap:RegulatedOperatingRevenue",
            "us-gaap:ElectricDomesticRegulatedRevenue",
            "us-gaap:HealthCareOrganizationRevenue",
            "us-gaap:RealEstateRevenueNet",
            "us-gaap:OperatingLeaseLeaseIncome",
            "ifrs-full:RevenueFromContractsWithCustomers",
            "ifrs-full:Revenue",
            "custom:TotalRevenues",
            "custom:Revenue",
        ),
        choice=TOTAL,
        name=r"^(?!.*other income)(total )?(net )?(operating )?(revenues?|sales)(,? net.*)?$|^(?!.*other income)total (net )?(operating )?(revenues?|sales)\b|^net (sales|revenues?)\b",
        said=r"^(total )?(net )?(operating )?revenues?(, net)?$|^(total )?net sales$",
        expected=True,
        worked_out_from=("net_interest_income", "non_interest_income"),
        ours="system:Revenue",
    ),
    Metric(
        key="selling_and_marketing_expense",
        label="Selling and Marketing Expense",
        statements=("income",),
        meaning="Selling and marketing expense, for companies that report it apart from general and administrative",
        tags=(
            "us-gaap:SellingAndMarketingExpense",
            "ifrs-full:SalesAndMarketingExpense",
        ),
    ),
    Metric(
        key="sga_expense",
        label="Selling, General and Administrative Expense",
        statements=("income",),
        meaning="Selling, general, and administrative expense",
        tags=(
            "us-gaap:SellingGeneralAndAdministrativeExpense",
            "us-gaap:GeneralAndAdministrativeExpense",
            "ifrs-full:SellingGeneralAndAdministrativeExpense",
        ),
    ),
    Metric(
        key="shares_basic",
        label="Weighted Average Number of Shares Outstanding, Basic",
        statements=(
            "income",
            "balancesheet",
        ),
        meaning="The average over the period, never the count on one day.",
        tags=(
            "us-gaap:WeightedAverageNumberOfSharesOutstandingBasic",
            "us-gaap:WeightedAverageNumberOfShareOutstandingBasicAndDiluted",
        ),
    ),
    Metric(
        key="shares_diluted",
        label="Weighted Average Number of Shares Outstanding, Diluted",
        statements=(
            "income",
            "balancesheet",
        ),
        meaning="The diluted average over the period, never the basic one or the count on one day.",
        tags=(
            "us-gaap:WeightedAverageNumberOfDilutedSharesOutstanding",
            "us-gaap:WeightedAverageNumberOfShareOutstandingBasicAndDiluted",
            "custom:WeightedAverageNumberOfSharesUsedInCalculatingEarningsPerOrdinaryShareMillionShares",
            "custom:WeightedAverageNumberOfSharesOutstandingDiluted",
            "ifrs-full:WeightedAverageShares",
        ),
    ),
    Metric(
        key="underwriting_expenses",
        label="Underwriting and Acquisition Expenses",
        statements=("income",),
        meaning="Insurance underwriting, commission, and policy acquisition expenses",
        tags=(
            "us-gaap:DeferredPolicyAcquisitionCostAmortizationExpense",
            "us-gaap:PolicyAcquisitionAndOtherUnderwritingExpenses",
            "us-gaap:OtherUnderwritingExpense",
            "us-gaap:UnderwritingExpenses",
        ),
        choice=TOTAL,
    ),
    Metric(
        key="accounts_payable",
        label="Accounts Payable, Current",
        statements=("balancesheet",),
        meaning="Current accounts payable",
        tags=(
            "us-gaap:AccountsPayableCurrent",
            "us-gaap:AccountsPayableAndOtherAccruedLiabilitiesCurrent",
            "ifrs-full:TradeAndOtherCurrentPayables",
        ),
    ),
    Metric(
        key="accounts_receivable",
        label="Accounts Receivable, Net",
        statements=("balancesheet",),
        meaning="Current trade accounts receivable, net",
        tags=(
            "us-gaap:AccountsReceivableNetCurrent",
            "us-gaap:ReceivablesNetCurrent",
            "custom:ReceivablesNet",
            "us-gaap:NotesAndLoansReceivableNetCurrent",
            "ifrs-full:TradeAndOtherCurrentReceivables",
        ),
    ),
    Metric(
        key="cash_and_equivalents",
        label="Cash and Cash Equivalents",
        statements=(
            "balancesheet",
            "cashflow",
        ),
        meaning="Cash and cash equivalents",
        tags=(
            "us-gaap:CashAndCashEquivalentsAtCarryingValue",
            "us-gaap:CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents",
            "us-gaap:CashAndCashEquivalents",
            "us-gaap:CashCashEquivalentsAndShortTermInvestments",
            "ifrs-full:CashAndCashEquivalents",
        ),
    ),
    Metric(
        key="current_assets",
        label="Total Current Assets",
        statements=("balancesheet",),
        meaning="Total current assets",
        tags=(
            "us-gaap:AssetsCurrent",
            "ifrs-full:CurrentAssets",
        ),
    ),
    Metric(
        key="current_liabilities",
        label="Total Current Liabilities",
        statements=("balancesheet",),
        meaning="Total current liabilities",
        tags=(
            "us-gaap:LiabilitiesCurrent",
            "ifrs-full:CurrentLiabilities",
        ),
    ),
    Metric(
        key="goodwill",
        label="Goodwill",
        statements=("balancesheet",),
        meaning="Goodwill",
        tags=(
            "us-gaap:Goodwill",
            "ifrs-full:Goodwill",
        ),
    ),
    Metric(
        key="intangibles",
        label="Intangible Assets, Net",
        statements=("balancesheet",),
        meaning="Intangible assets, net (excluding goodwill)",
        tags=(
            "us-gaap:IntangibleAssetsNetExcludingGoodwill",
            "us-gaap:FiniteLivedIntangibleAssetsNet",
            "us-gaap:OtherIntangibleAssetsNet",
            "ifrs-full:IntangibleAssetsOtherThanGoodwill",
        ),
    ),
    Metric(
        key="interest_earning_assets",
        label="Interest-Earning Assets",
        statements=("balancesheet",),
        meaning="Total interest-earning assets for banks and financial institutions",
        tags=(
            "us-gaap:InterestEarningAssets",
            "custom:InterestEarningAssets",
        ),
    ),
    Metric(
        key="inventory",
        label="Inventory, Net",
        statements=("balancesheet",),
        meaning="Total inventories, net",
        tags=(
            "us-gaap:InventoryNet",
            "us-gaap:InventoryFinishedGoodsNetOfReserves",
            "us-gaap:InventoryFinishedGoods",
            "us-gaap:FIFOInventoryAmount",
            "ifrs-full:Inventories",
        ),
    ),
    Metric(
        key="liabilities_and_stockholders_equity",
        label="Total Liabilities and Stockholders' Equity",
        statements=("balancesheet",),
        meaning="Total liabilities and stockholders' equity",
        tags=(
            "us-gaap:LiabilitiesAndStockholdersEquity",
            "ifrs-full:EquityAndLiabilities",
        ),
    ),
    Metric(
        key="long_term_debt",
        label="Long-Term Debt",
        statements=("balancesheet",),
        meaning="Long-term debt, noncurrent",
        tags=(
            "us-gaap:LongTermDebtNoncurrent",
            "us-gaap:LongTermDebtAndCapitalLeaseObligations",
            "us-gaap:LongTermDebt",
            "us-gaap:ConvertibleDebtNoncurrent",
            "us-gaap:SecuredLongTermDebt",
            "custom:DebtAndFinanceLeasesNoncurrent",
            "ifrs-full:NoncurrentPortionOfNoncurrentBorrowings",
        ),
        alike=(
            "us-gaap:LongTermDebtNoncurrent",
            "us-gaap:LongTermDebtAndCapitalLeaseObligations",
        ),
    ),
    Metric(
        key="operating_lease_current",
        label="Operating Lease Liability, Current",
        statements=("balancesheet",),
        meaning="Current operating lease liabilities",
        tags=(
            "us-gaap:OperatingLeaseLiabilityCurrent",
            "custom:OperatingLeaseLiabilitiesCurrent",
        ),
    ),
    Metric(
        key="operating_lease_noncurrent",
        label="Operating Lease Liability, Noncurrent",
        statements=("balancesheet",),
        meaning="Noncurrent operating lease liabilities",
        tags=(
            "us-gaap:OperatingLeaseLiabilityNoncurrent",
            "us-gaap:CapitalLeaseObligationsNoncurrent",
        ),
    ),
    Metric(
        key="ppe_net",
        label="Property, Plant and Equipment, Net",
        statements=("balancesheet",),
        meaning="Property, plant, and equipment, net",
        tags=(
            "us-gaap:PropertyPlantAndEquipmentNet",
            "us-gaap:PropertyPlantAndEquipmentAndFinanceLeaseRightOfUseAssetAfterAccumulatedDepreciationAndAmortization",
            "custom:PropertyPlantAndEquipment",
            "ifrs-full:PropertyPlantAndEquipment",
        ),
        alike=(
            "us-gaap:PropertyPlantAndEquipmentNet",
            "us-gaap:PropertyPlantAndEquipmentAndFinanceLeaseRightOfUseAssetAfterAccumulatedDepreciationAndAmortization",
        ),
    ),
    Metric(
        key="retained_earnings",
        label="Retained Earnings",
        statements=("balancesheet",),
        meaning="Retained earnings (accumulated deficit)",
        tags=(
            "us-gaap:RetainedEarningsAccumulatedDeficit",
            "ifrs-full:RetainedEarnings",
        ),
    ),
    Metric(
        key="short_term_debt",
        label="Short-Term Debt",
        statements=("balancesheet",),
        meaning="All debt due within a year: short-term borrowings and the current part of long-term debt.",
        tags=(
            "us-gaap:LongTermDebtCurrent",
            "us-gaap:ShortTermBorrowings",
            "us-gaap:DebtCurrent",
            "us-gaap:LongTermDebtAndCapitalLeaseObligationsCurrent",
            "us-gaap:ConvertibleDebtCurrent",
            "us-gaap:LinesOfCreditCurrent",
            "us-gaap:CommercialPaper",
            "us-gaap:OtherShortTermBorrowings",
            "custom:DebtAndFinanceLeasesCurrent",
            "ifrs-full:CurrentBorrowingsAndCurrentPortionOfNoncurrentBorrowings",
        ),
        choice=SUM,
        parts=(
            Part(
                (
                    "us-gaap:DebtCurrent",
                    "ifrs-full:CurrentBorrowingsAndCurrentPortionOfNoncurrentBorrowings",
                ),
                covers=(
                    "us-gaap:LongTermDebtCurrent",
                    "us-gaap:LongTermDebtAndCapitalLeaseObligationsCurrent",
                    "custom:DebtAndFinanceLeasesCurrent",
                    "us-gaap:ConvertibleDebtCurrent",
                    "us-gaap:ShortTermBorrowings",
                    "us-gaap:CommercialPaper",
                    "us-gaap:LinesOfCreditCurrent",
                    "us-gaap:OtherShortTermBorrowings",
                ),
            ),
            Part(
                (
                    "us-gaap:LongTermDebtCurrent",
                    "us-gaap:LongTermDebtAndCapitalLeaseObligationsCurrent",
                    "custom:DebtAndFinanceLeasesCurrent",
                )
            ),
            Part(("us-gaap:ConvertibleDebtCurrent",)),
            Part(
                ("us-gaap:ShortTermBorrowings",),
                covers=(
                    "us-gaap:CommercialPaper",
                    "us-gaap:LinesOfCreditCurrent",
                    "us-gaap:OtherShortTermBorrowings",
                ),
            ),
            Part(("us-gaap:CommercialPaper",)),
            Part(("us-gaap:LinesOfCreditCurrent",)),
            Part(("us-gaap:OtherShortTermBorrowings",)),
        ),
    ),
    Metric(
        key="short_term_investments",
        label="Short-Term Investments",
        statements=("balancesheet",),
        meaning="Short-term marketable securities and investments",
        tags=(
            "us-gaap:MarketableSecuritiesCurrent",
            "us-gaap:ShortTermInvestments",
            "us-gaap:AvailableForSaleSecuritiesDebtSecuritiesCurrent",
            "us-gaap:AvailableForSaleSecuritiesCurrent",
            "us-gaap:DebtSecuritiesCurrent",
            "us-gaap:EquitySecuritiesFvNi",
            "ifrs-full:OtherCurrentFinancialAssets",
        ),
        choice=TOTAL,
    ),
    Metric(
        key="stockholders_equity",
        label="Total Stockholders' Equity",
        statements=("balancesheet",),
        meaning="Equity of the shareholders of the parent company.",
        tags=(
            "us-gaap:StockholdersEquity",
            "us-gaap:StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
            "ifrs-full:EquityAttributableToOwnersOfParent",
            "ifrs-full:Equity",
        ),
        expected=True,
        worked_out_from=("total_equity", "minority_equity"),
    ),
    Metric(
        key="total_equity",
        label="Total Equity, Including Noncontrolling Interests",
        statements=("balancesheet",),
        meaning="Equity of the parent's shareholders and of the noncontrolling interests together.",
        tags=(
            "us-gaap:StockholdersEquityIncludingPortionAttributableToNoncontrollingInterest",
            "ifrs-full:Equity",
        ),
    ),
    Metric(
        key="minority_equity",
        label="Noncontrolling Interests",
        statements=("balancesheet",),
        meaning="The part of the total equity that belongs to noncontrolling interests.",
        tags=(
            "us-gaap:MinorityInterest",
            "ifrs-full:NoncontrollingInterests",
        ),
    ),
    Metric(
        key="total_assets",
        label="Total Assets",
        statements=("balancesheet",),
        meaning="Total consolidated assets",
        tags=(
            "us-gaap:Assets",
            "ifrs-full:Assets",
        ),
        expected=True,
    ),
    Metric(
        key="total_deposits",
        label="Total Deposits",
        statements=("balancesheet",),
        meaning="Total customer deposits held by banks and depository institutions",
        tags=(
            "us-gaap:Deposits",
            "us-gaap:DepositsDomestic",
            "us-gaap:InterestBearingDepositLiabilities",
            "ifrs-full:DepositsFromCustomers",
        ),
    ),
    Metric(
        key="total_liabilities",
        label="Total Liabilities",
        statements=("balancesheet",),
        meaning="Total consolidated liabilities",
        tags=(
            "us-gaap:Liabilities",
            "ifrs-full:Liabilities",
        ),
    ),
    Metric(
        key="total_loans",
        label="Total Loans and Leases",
        statements=("balancesheet",),
        meaning="Total net loans and leases held by depository/lending institutions",
        tags=(
            "us-gaap:LoansAndLeasesReceivableNetReportedAmount",
            "us-gaap:FinancingReceivableExcludingAccruedInterestAfterAllowanceForCreditLoss",
            "us-gaap:LoansAndLeasesReceivableGrossCarryingAmount",
            "us-gaap:NotesReceivableNet",
            "ifrs-full:LoansAndAdvancesToCustomers",
        ),
        choice=TOTAL,
    ),
    Metric(
        key="capex",
        label="Capital Expenditure",
        statements=("cashflow",),
        meaning="Capital expenditures (purchases of property, plant, and equipment)",
        tags=(
            "us-gaap:PaymentsToAcquirePropertyPlantAndEquipment",
            "us-gaap:PaymentsToAcquireProductiveAssets",
            "us-gaap:PaymentsToAcquireOtherProductiveAssets",
            "ifrs-full:PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities",
            "ifrs-full:PurchaseOfPropertyPlantAndEquipment",
        ),
        said=r"^capital expenditures?$|^(purchases?|acquisitions?|additions?|payments|expenditures) (of|to|for|to acquire) (property|premises)(,? plant,?)?,? (and|&) equipment(,? net)?$",
        expected=True,
    ),
    Metric(
        key="debt_repayments",
        label="Repayments of Debt",
        statements=("cashflow",),
        meaning="Borrowings paid back, long and short term together, without lease payments. Principal repayments of short-term and long-term debt",
        tags=(
            "us-gaap:RepaymentsOfLongTermDebt",
            "us-gaap:RepaymentsOfDebt",
            "us-gaap:RepaymentsOfShortTermDebt",
            "us-gaap:RepaymentsOfLongTermDebtAndCapitalSecurities",
            "us-gaap:RepaymentsOfDebtAndCapitalLeaseObligations",
            "us-gaap:RepaymentsOfConvertibleDebt",
            "us-gaap:RepaymentsOfDebtMaturingInMoreThanThreeMonths",
            "us-gaap:RepaymentsOfNotesPayable",
        ),
        choice=SUM,
        parts=(
            Part(
                (
                    "us-gaap:RepaymentsOfDebt",
                    "us-gaap:RepaymentsOfDebtAndCapitalLeaseObligations",
                ),
                covers=(
                    "us-gaap:RepaymentsOfLongTermDebt",
                    "us-gaap:RepaymentsOfLongTermDebtAndCapitalSecurities",
                    "us-gaap:RepaymentsOfDebtMaturingInMoreThanThreeMonths",
                    "us-gaap:RepaymentsOfShortTermDebt",
                    "us-gaap:RepaymentsOfNotesPayable",
                    "us-gaap:RepaymentsOfConvertibleDebt",
                ),
            ),
            Part(
                (
                    "us-gaap:RepaymentsOfLongTermDebt",
                    "us-gaap:RepaymentsOfLongTermDebtAndCapitalSecurities",
                    "us-gaap:RepaymentsOfDebtMaturingInMoreThanThreeMonths",
                )
            ),
            Part(("us-gaap:RepaymentsOfShortTermDebt",)),
            Part(("us-gaap:RepaymentsOfNotesPayable",)),
            Part(("us-gaap:RepaymentsOfConvertibleDebt",)),
        ),
    ),
    Metric(
        key="depreciation_amortization",
        label="Depreciation, Depletion and Amortization",
        statements=(
            "cashflow",
            "income",
        ),
        meaning="Depreciation, depletion, and amortization (D&A)",
        tags=(
            "us-gaap:DepreciationDepletionAndAmortization",
            "us-gaap:DepreciationAndAmortization",
            "us-gaap:OtherDepreciationAndAmortization",
            "us-gaap:AmortizationOfIntangibleAssets",
            "custom:AmortizationAndImpairmentOfIntangibleAssets",
            "ifrs-full:AdjustmentsForDepreciationAndAmortisationExpense",
        ),
    ),
    Metric(
        key="dividends_paid",
        label="Payments of Dividends",
        statements=("cashflow",),
        meaning="Cash dividends paid on common stock",
        tags=(
            "us-gaap:PaymentsOfDividendsCommonStock",
            "us-gaap:PaymentsOfDividends",
            "us-gaap:PaymentsOfOrdinaryDividends",
            "ifrs-full:DividendsPaidClassifiedAsFinancingActivities",
        ),
    ),
    Metric(
        key="interest_paid",
        label="Interest Paid, Net",
        statements=("cashflow",),
        meaning="Cash paid for interest",
        tags=(
            "us-gaap:InterestPaidNet",
            "ifrs-full:InterestPaidClassifiedAsOperatingActivities",
            "ifrs-full:InterestPaidClassifiedAsFinancingActivities",
        ),
    ),
    Metric(
        key="operating_cash_flow",
        label="Net Cash Provided by (Used in) Operating Activities",
        statements=("cashflow",),
        meaning="Net cash provided by operating activities (OCF)",
        tags=(
            "us-gaap:NetCashProvidedByUsedInOperatingActivities",
            "us-gaap:NetCashProvidedByUsedInOperatingActivitiesContinuingOperations",
            "us-gaap:NetCashProvidedByUsedInContinuingOperations",
            "custom:NetCashProvidedByUsedInOperatingActivities",
            "ifrs-full:CashFlowsFromUsedInOperatingActivities",
        ),
        expected=True,
    ),
    Metric(
        key="share_based_compensation",
        label="Share-Based Compensation",
        statements=(
            "cashflow",
            "income",
        ),
        meaning="Non-cash share-based compensation expense",
        tags=(
            "us-gaap:ShareBasedCompensation",
            "us-gaap:EmployeeBenefitsAndShareBasedCompensationNoncash",
            "ifrs-full:AdjustmentsForSharebasedPayments",
        ),
    ),
    Metric(
        key="share_repurchases",
        label="Payments for Repurchase of Common Stock",
        statements=("cashflow",),
        meaning="Cash paid to buy back own shares.",
        tags=("us-gaap:PaymentsForRepurchaseOfCommonStock",),
    ),
)

_BY_KEY = {m.key: m for m in METRICS}


def metric(key: str) -> Metric:
    return _BY_KEY[key]
