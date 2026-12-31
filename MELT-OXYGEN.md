# Oxygen at the evaporating surface

For a one-hour outflow step let \(q=\sum_i\nu_i J_i\) be the signed
evaporative oxygen source and let \(U>0\) mean oxygen enters the melt.
Both are in mol O₂/h. At the opening temperature freeze the melt fugacity
\(f\), the effective capacity \(C_m\) (mol O₂ per natural log unit,
including the liquid fraction), and \(a=1-\exp(-3600 k_O/d)\), where
\(k_O\) is in m/s and melt depth \(d\) in m.

The passive relaxation law at constant interface pressure \(p\) integrates
to \(\Delta\ln f=a\ln(p/f)\). Multiplying by capacity gives the exchange
over this hour. Evaluate it inside the existing interface pressure root.

\[
 U(p)=C_m a\ln(p/f),\qquad
 p=R\big(q(p)-U(p)\big).
\]

Here \(R\) denotes the gas balance, including the outlet, cover and film
or crown return. Each species sees this same \(p\). Convert Pa to bar
before comparing to the stored base-10 log fugacity. Convert \(U\) to
mol/s by dividing by 3600 before subtracting it from the gas source.
The inlet contributes to bulk flow and available oxygen once. It adds no
reaction gradient across the film.

For linear resistance \(R>0\), \(dp/dU=-R/(1-Rq')<0\) since \(q'\le0\).
Thus \(U-C_m a\ln(p(U)/f)\) increases strictly. Equivalently the residual
in pressure increases since the source falls and demand rises. Using
pressure as the coordinate saves a second root. The previous exchange
gives the first trial \(f\exp(U_{prev}/(C_m a))\) within the bracket.

Release cannot exceed half the opening ferric oxide or the outlet's spare
capacity. Uptake cannot exceed a quarter of the opening FeO or available
gas including this hour's signed source and inlet. At a limit the pressure
solve continues with the funded flow. Withheld respeciation or zero
capacity leaves the original gas equation. Settlement books
\(4\,FeO+O_2\rightleftharpoons2\,Fe_2O_3\) and changes \(\ln f\) by
the posted oxygen divided by capacity. A shortfall is reported separately.

## Worked hour

For staged hour 5, \(f=10^{-4}\) Pa and \(C_m a\approx0.8103\) mol.
At \(p=1.0331481\times10^{-4}\) Pa the logarithm is about 0.03261.
The melt absorbs 0.026426 mol of the 0.026429 mol produced. About
\(2.84\times10^{-6}\) mol O₂ remains for the outlet. The melt loses
0.105705 mol FeO and gains 0.052852 mol Fe₂O₃. Counting atoms gives
the same Fe on both sides and two additional oxygen atoms per O₂ taken up.
