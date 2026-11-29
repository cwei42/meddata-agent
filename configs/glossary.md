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
