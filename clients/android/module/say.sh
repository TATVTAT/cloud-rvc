# say 中文 英文：按系统语言输出其中一种
language=$(getprop persist.sys.locale)
case "${language:-$(getprop ro.product.locale)}" in
  zh*) say() { echo "$1"; } ;;
  *) say() { echo "$2"; } ;;
esac
