Clinic vocabulary (configs/glossary.md - edit freely, it is added to the agent's instructions):
- Fraction = Fx = Fraktion = 分次: one treatment session; in adaptive cases each fraction has its own plan
  (one plan= in list_series).
- FD = delivered dose: the dose actually delivered in that fraction (after adaptation).
- FP = predicted / planned dose: the dose of the plan as predicted on that day's anatomy, before delivery.
- A fraction folder can hold an FD and an FP folder; plans with the same label then get the folder in their name
  (e.g. 'AKZ01_FX6_ADAPT FD' and 'AKZ01_FX6_ADAPT FP'). "Fraction 6" alone means both; "the delivered dose of
  fraction 6" means the FD one.
- Plan names are the structure set labels of the data; a label like 'AKZ01_FX6_ADAPT' is fraction 6, a plan
  without a fraction number (usually the first by date) is the initial / baseline plan.
- "How many fractions / Wie viele Fraktionen / 分几次照射" asks for the number of treatment sessions of a plan: read
  "N fractions planned" in the plan line of the list_series header (from the RT plan). A fraction number in a
  label (FX6) is something else - which session a plan is for - and a label without one does not mean 1 fraction.
- CBCT from an Elekta XVI system are not DICOM (.SCAN reconstructions, .his projections, .INI text files): use
  list_xvi for them, not list_series. XVI grey values are not HU.
