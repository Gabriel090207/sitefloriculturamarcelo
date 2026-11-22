# Catálogo derivado do TOTEM

`totem_catalog.json` é um artefato gerado e versionado no Git. Não editar à mão.
A única fonte de manutenção é `frontend/src/data/produtos.js`. Nenhum preço vem
 do seed ou do Firestore. O gerador seleciona Buquês, CoroasdeRosas e
CoroasdeCampo, conforme os controles atuais de `Totem.jsx`.

## Comandos

Com Node.js 20 ou superior, na raiz do repositório completo:

```sh
node scripts/generate-totem-catalog.mjs
node scripts/generate-totem-catalog.mjs --check
node --test scripts/generate-totem-catalog.test.mjs
```

Os caminhos são resolvidos em relação ao script, independentemente do diretório
atual. Após alterar a fonte oficial, gerar novamente, verificar e incluir o JSON
no mesmo commit. `--check` não escreve arquivos e termina com código diferente
de zero se o artefato estiver ausente, diferente ou desatualizado.

## Formato e precisão

Cada produto preserva `id`, `name`, `category` e `price` exatamente da origem.
`price_cents` é um inteiro positivo calculado com BigInt, sem ponto flutuante.
São aceitos preços brasileiros como `R$ 1,00` e `R$ 1.234,56`. Valores com
frações de centavo são rejeitados, sem arredondamento implícito.

O JSON usa UTF-8, produtos ordenados por ID e nenhuma data de geração. A versão
SHA-256 considera o conteúdo canônico: schema, moeda, categorias e produtos
permitidos, incluindo preços textuais e em centavos. Reordenar o array original
não muda a versão. Alterações em descrições, imagens ou produtos fora do TOTEM
não mudam o catálogo derivado.

IDs duplicados são rejeitados em toda a origem. Nome e preço são validados nos
produtos selecionados. Cada categoria permitida deve conter produtos. Um teste
compara a lista de categorias com os controles atuais do TOTEM.

## Backend e publicação

O arquivo fica dentro de `backend/` para acompanhar o checkout Git utilizado
pelo Render, sem depender do frontend no ambiente de execução. Uma leitura
Python futura pode usar `Path(__file__).resolve().parent / 'totem_catalog.json'`
a partir de um módulo localizado nesta pasta, com `json.loads` e UTF-8.
Nenhuma rota ou cobrança utiliza este catálogo nesta etapa.

A geração/verificação exige o repositório completo; não deve ser executada
assumindo que o serviço com Root Directory `backend/` possui a origem frontend.
Não houve mudança nos comandos de build ou start do Render, nem no Vite.

**Limitação:** `--check` verifica a correspondência local entre origem e artefato;
não obriga sua execução no deploy e não compara as versões publicadas na
HostGator e no Render. A versão interna, sozinha, não prova atualização.
Integração obrigatória no build, negociação de versões em execução e bloqueio
de cobranças com versões incompatíveis serão etapas posteriores. Este gerador
não resolve a sincronização em produção e não habilita pagamentos.
